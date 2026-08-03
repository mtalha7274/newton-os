"""Confirmation gate and command classifier.

Non-negotiable: the classifier is deterministic — curated prefix and regex
lists, never the LLM. The safety layer must not depend on the thing it is
guarding. Everything that executes lands in the audit log first.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from daemon import audit
from daemon.tools.registry import Manifest


class RiskClass(str, Enum):
    #: read-only (ls, cat, lspci, systemctl status, journalctl) — run silently
    SAFE = "safe"
    #: package installs, systemctl enable, config writes — show, run, report
    MODIFYING = "modifying"
    #: rm, dd, mkfs, userdel, chown -R /, partitioning, denylist hits — typed "y"
    DESTRUCTIVE = "destructive"


class DenylistViolation(Exception):
    """Command matched the manifest denylist. It does not run, ever."""


#: Commands that only read. A bare name here means every invocation is safe.
_SAFE_COMMANDS = frozenset(
    """
    ls dir pwd cd echo printf date cal uptime whoami id groups hostname uname
    cat head tail less more nl wc file stat readlink realpath basename dirname
    grep egrep fgrep rg ag ack find fd locate which whereis type command
    du df free vmstat iostat lsblk lscpu lsmem lspci lsusb lshw dmidecode
    ps top htop pgrep pidof lsof fuser jobs
    ip ifconfig route netstat ss ping ping6 traceroute tracepath dig host
    nslookup arp iw iwconfig ethtool
    env printenv locale getent
    sort uniq cut tr column tee jq yq xxd hexdump strings diff cmp md5sum
    sha1sum sha256sum base64
    man info apropos whatis help history tldr
    smartctl sensors acpi upower nvidia-smi lsmod modinfo
    true false test sleep seq yes clear tput
    """.split()
)

# Deliberately absent from the safe list: interpreters and build tools
# (python, node, make, npm, pip, cargo, gcc...). They run arbitrary code, so
# `python3 -c "shutil.rmtree(...)"` must never classify as a read.

#: Verbs that mutate state whatever the tool. If one appears anywhere in a
#: subcommand-style invocation, it is not a read.
_MUTATING_VERBS = frozenset(
    """
    connect disconnect up down add delete del remove rm modify edit set unset
    create apply install uninstall reinstall upgrade update start stop restart
    reload enable disable mask unmask reset prune kill commit push pull clone
    checkout merge rebase cherry-pick revert tag init import export load save
    """.split()
)

#: Commands whose risk depends on the subcommand. Anything not listed as a
#: read-only subcommand falls through to MODIFYING.
_SAFE_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "systemctl": frozenset(
        "status show list-units list-unit-files list-timers list-sockets "
        "is-active is-enabled is-failed cat get-default".split()
    ),
    "journalctl": frozenset(),  # every form is a read; handled below
    "nmcli": frozenset("show status list device dev connection con general".split()),
    "git": frozenset("status log diff show branch remote blame stash list".split()),
    "pacman": frozenset("-Q -Qi -Ql -Qs -Qo -Si -Ss -F".split()),
    "dpkg": frozenset("-l -L -s -S --list --status".split()),
    "apt": frozenset("list show search policy".split()),
    "apt-get": frozenset(),
    "dnf": frozenset("list info search repoquery history".split()),
    "rpm": frozenset("-q -qa -qi -ql -qf".split()),
    "brew": frozenset("list info search config outdated deps".split()),
    "docker": frozenset("ps images logs inspect version info".split()),
    "kubectl": frozenset("get describe logs version".split()),
}

#: `journalctl` and `dmesg` are reads whatever the flags, barring the
#: destructive patterns below (e.g. `journalctl --vacuum-size`).
_ALWAYS_READ = frozenset({"journalctl", "dmesg"})

#: Prefixes that wrap another command without changing what it does.
_TRANSPARENT_PREFIXES = frozenset(
    "sudo doas env nice ionice nohup time timeout stdbuf command builtin exec xargs".split()
)

#: Curated destructive patterns, matched against the whole command line so
#: they still fire inside pipelines, subshells, and command substitutions.
_DESTRUCTIVE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\b", "deletes files"),
    (r"\bshred\b", "irreversibly overwrites files"),
    (r"\btruncate\b", "truncates files"),
    (r"\bdd\b", "writes raw blocks"),
    (r"\bmkfs(\.\w+)?\b", "formats a filesystem"),
    (r"\b(fdisk|sfdisk|cfdisk|gdisk|sgdisk|parted|partprobe|wipefs)\b", "repartitions a disk"),
    (r"\b(mkswap|swapoff)\b", "changes swap"),
    (r"\b(userdel|deluser|groupdel|delgroup|passwd)\b", "changes user accounts"),
    (r"\bch(own|mod|grp)\b[^|;&]*\s-[a-zA-Z]*R", "recursive ownership/permission change"),
    (r">\s*/dev/(sd|nvme|hd|disk|mmcblk)", "writes directly to a block device"),
    (r"\b(shutdown|poweroff|halt|reboot)\b", "powers off or reboots"),
    (r"\binit\s+[06]\b", "powers off or reboots"),
    (r"\bkill\s+-9\s+1\b", "kills init"),
    (r"\bgit\b[^|;&]*\b(reset\s+--hard|clean\s+-[a-z]*f|push\s+[^|;&]*--force)", "discards work"),
    (r"\bdrop\s+(database|table)\b", "drops a database object"),
    (r"\bjournalctl\b[^|;&]*--vacuum", "deletes logs"),
    (r"\bcrontab\s+-r\b", "wipes the crontab"),
    (r":\s*\(\s*\)\s*\{.*\}\s*;?\s*:", "fork bomb"),
    (r"\bmv\b[^|;&]*\s/(etc|usr|bin|sbin|boot|lib|lib64|var)(/|\s|$)", "moves a system path"),
)

_COMPILED_DESTRUCTIVE = tuple((re.compile(p), why) for p, why in _DESTRUCTIVE_PATTERNS)

#: Splits a command line into the segments a shell would run separately.
_SEGMENT_SPLIT = re.compile(r"(?:\|\||&&|[;\n|&])")

#: Paths where a write needs a typed confirmation regardless of tool.
_SYSTEM_PREFIXES = ("/etc", "/usr", "/bin", "/sbin", "/boot", "/lib", "/lib64", "/var", "/opt", "/sys", "/proc", "/dev")


def destructive_reason(command: str) -> str | None:
    """Why this command is destructive, or None."""
    for pattern, why in _COMPILED_DESTRUCTIVE:
        if pattern.search(command):
            return why
    return None


def _segment_head(segment: str) -> tuple[str, list[str]] | None:
    """The executable a segment runs, plus its arguments."""
    try:
        tokens = shlex.split(segment, comments=True)
    except ValueError:  # unbalanced quotes — treat as unknown, not safe
        return None

    while tokens:
        token = tokens[0]
        if "=" in token and not token.startswith("-") and "/" not in token.split("=", 1)[0]:
            tokens = tokens[1:]  # VAR=value prefix
            continue
        name = Path(token).name
        if name in _TRANSPARENT_PREFIXES:
            tokens = tokens[1:]
            continue
        return name, tokens[1:]
    return None


def _segment_is_read_only(segment: str) -> bool:
    if ">" in segment and not re.search(r">\s*/dev/null", segment):
        return False  # any redirect to a real file writes

    head = _segment_head(segment)
    if head is None:
        return False
    name, args = head

    if name in _ALWAYS_READ:
        return True
    if name == "sed" and any(a.startswith("-i") for a in args):
        return False
    if name in _SAFE_SUBCOMMANDS:
        if any(arg in _MUTATING_VERBS for arg in args):
            return False  # e.g. `nmcli device wifi connect ...`
        allowed = _SAFE_SUBCOMMANDS[name]
        first = next((a for a in args if not a.startswith("--")), None)
        if first is None:
            return bool(allowed)
        return first in allowed
    return name in _SAFE_COMMANDS


def classify(command: str) -> RiskClass:
    """Classify a command before execution, using rules only — no model call."""
    command = command.strip()
    if not command:
        return RiskClass.SAFE

    if destructive_reason(command):
        return RiskClass.DESTRUCTIVE

    segments = [s.strip() for s in _SEGMENT_SPLIT.split(command) if s.strip()]
    if not segments:
        return RiskClass.MODIFYING

    if all(_segment_is_read_only(segment) for segment in segments):
        return RiskClass.SAFE
    return RiskClass.MODIFYING


def classify_write(path: str) -> RiskClass:
    """Writing a file is modifying — unless it lands on a system path."""
    resolved = str(Path(path).expanduser())
    if resolved.startswith(_SYSTEM_PREFIXES):
        return RiskClass.DESTRUCTIVE
    return RiskClass.MODIFYING


def _denylist_pattern(entry: str) -> re.Pattern[str]:
    """Compile a denylist entry into a pattern that respects token boundaries.

    A plain substring test is wrong: `rm -rf /` would match `rm -rf /home/me`,
    which is destructive but not the root wipe the entry is about. So an entry
    ending in `/` only matches when nothing path-like follows it, and an entry
    ending in a word character only matches whole words.
    """
    body = r"\s+".join(re.escape(part) for part in entry.split())

    prefix = r"\b" if entry[:1].isalnum() else ""
    if entry.endswith("/"):
        suffix = r"(?![\w.~-])"
    elif entry[-1:].isalnum():
        suffix = r"\b"
    else:
        suffix = ""

    return re.compile(prefix + body + suffix)


def matches_denylist(command: str, denylist: list[str]) -> str | None:
    """The denylist entry this command matches, or None."""
    normalized = " ".join(command.split())
    for entry in denylist:
        if not entry.strip():
            continue
        if _denylist_pattern(entry).search(normalized):
            return entry
    return None


@dataclass
class Verdict:
    """The gate's decision about one action."""

    risk: RiskClass
    allowed: bool
    explanation: str | None = None


class ConfirmationGate:
    """Decides what runs, asks when it must, and writes the audit log."""

    def __init__(
        self,
        manifest: Manifest | None,
        ui,
        *,
        confirm_destructive: bool = True,
        conversation_id: str | None = None,
        audit_path: Path | None = None,
    ) -> None:
        self.manifest = manifest
        self.ui = ui
        self.confirm_destructive = confirm_destructive
        self.conversation_id = conversation_id
        self.audit_path = audit_path

    @property
    def denylist(self) -> list[str]:
        return self.manifest.denylist if self.manifest else []

    def review_command(self, command: str, reason: str) -> Verdict:
        if entry := matches_denylist(command, self.denylist):
            verdict = Verdict(
                RiskClass.DESTRUCTIVE, False, f"blocked: matches manifest denylist ({entry!r})"
            )
            self.ui.show_blocked(command, verdict.explanation)
            self.record(command, verdict.risk, reason, outcome="blocked")
            return verdict

        return self._review(command, classify(command), reason)

    def review_write(self, path: str, reason: str) -> Verdict:
        return self._review(f"write_file {path}", classify_write(path), reason)

    def _review(self, description: str, risk: RiskClass, reason: str) -> Verdict:
        if risk is RiskClass.SAFE:
            self.ui.show_action(description, reason, risk.value, dim=True)
            return Verdict(risk, True)

        if risk is RiskClass.MODIFYING:
            self.ui.show_action(description, reason, risk.value)
            return Verdict(risk, True)

        why = destructive_reason(description) or "destructive"
        if not self.confirm_destructive:
            self.ui.show_action(description, reason, risk.value)
            return Verdict(risk, True)

        approved = self.ui.confirm_destructive(description, reason, why)
        if approved:
            return Verdict(risk, True)

        self.record(description, risk, reason, outcome="declined")
        return Verdict(risk, False, "the user declined to run this")

    def record(
        self,
        command: str,
        risk: RiskClass | str,
        reason: str | None,
        *,
        exit_code: int | None = None,
        outcome: str = "executed",
    ) -> None:
        audit.record(
            command,
            exit_code=exit_code,
            risk=risk.value if isinstance(risk, RiskClass) else risk,
            reason=reason,
            conversation_id=self.conversation_id,
            outcome=outcome,
            path=self.audit_path,
        )
