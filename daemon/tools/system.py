"""System tools — the daemon's hands on the OS.

Each tool is a Pydantic input model plus a handler. The registry turns the
models into provider tool schemas, so adding a tool never means writing a
JSON schema by hand.

Nothing here decides whether an action is allowed; that is daemon.safety's
job, and the registry calls it before any handler runs.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from daemon.config import STATE_DIR
from daemon.tools.registry import ToolRegistry, ToolResult, ToolSpec

#: Tool output is conversation context — cap it so one `find /` cannot eat the
#: whole window. Phase 3.4 revisits this with real summarisation.
MAX_OUTPUT_CHARS = 6_000
MAX_FILE_CHARS = 100_000
COMMAND_TIMEOUT_SECONDS = 120

BACKUP_DIR = STATE_DIR / "backups"

_PACKAGE_MANAGERS = ("pacman", "apt", "apt-get", "dnf", "yum", "zypper", "apk", "brew")


# --------------------------------------------------------------------------
# input models
# --------------------------------------------------------------------------


class RunCommand(BaseModel):
    cmd: str = Field(description="The exact shell command to run.")
    reason: str = Field(
        description="One line on why this command, shown to the user before it runs."
    )


class ReadFile(BaseModel):
    path: str = Field(description="Absolute path, or ~ for the user's home.")


class WriteFile(BaseModel):
    path: str = Field(description="Absolute path, or ~ for the user's home.")
    content: str = Field(description="The complete new contents of the file.")
    reason: str = Field(description="One line on why this file is being written.")


class GetSystemInfo(BaseModel):
    pass


class SearchLogs(BaseModel):
    query: str = Field(description="Case-insensitive substring or regex to look for.")
    since: str | None = Field(
        default=None,
        description="How far back, e.g. '1 hour ago', 'today', '2026-08-01'. Defaults to this boot.",
    )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    dropped = len(text) - limit
    return f"{text[:limit]}\n[... {dropped} more characters truncated ...]"


def _capture(argv: list[str], timeout: int = 10) -> str | None:
    """Run a fixed argv (no shell) and return stdout, or None if unavailable."""
    if not shutil.which(argv[0]):
        return None
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() or None


def _read_text(path: str) -> str | None:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return None


def detect_package_manager() -> str:
    for name in _PACKAGE_MANAGERS:
        if shutil.which(name):
            return name
    return "unknown"


def detect_init() -> str:
    if Path("/run/systemd/system").exists():
        return "systemd"
    if platform.system() == "Darwin":
        return "launchd"
    if Path("/sbin/openrc").exists():
        return "openrc"
    return "unknown"


def detect_distro() -> str:
    if release := _read_text("/etc/os-release"):
        match = re.search(r'^PRETTY_NAME="?(.+?)"?$', release, re.MULTILINE)
        if match:
            return match.group(1)
    if platform.system() == "Darwin":
        return f"macOS {platform.mac_ver()[0]}".strip()
    return platform.system() or "unknown"


def machine_facts() -> dict[str, str]:
    """The values a manifest's `context` block can interpolate."""
    return {
        "pkg": detect_package_manager(),
        "init": detect_init(),
        "distro": detect_distro(),
        "arch": platform.machine(),
        "hostname": platform.node(),
        "kernel": platform.release(),
    }


def _cpu_model() -> str:
    if info := _read_text("/proc/cpuinfo"):
        match = re.search(r"^model name\s*:\s*(.+)$", info, re.MULTILINE)
        if match:
            return match.group(1).strip()
    if brand := _capture(["sysctl", "-n", "machdep.cpu.brand_string"]):
        return brand
    return platform.processor() or "unknown"


def memory_gb() -> dict[str, float | None]:
    if info := _read_text("/proc/meminfo"):
        values = dict(re.findall(r"^(\w+):\s+(\d+) kB$", info, re.MULTILINE))
        total = int(values.get("MemTotal", 0)) / 1024 / 1024
        available = int(values.get("MemAvailable", 0)) / 1024 / 1024
        return {"total_gb": round(total, 1), "available_gb": round(available, 1)}
    if size := _capture(["sysctl", "-n", "hw.memsize"]):
        return {"total_gb": round(int(size) / 1024**3, 1), "available_gb": None}
    return {"total_gb": None, "available_gb": None}


def disks() -> list[dict[str, float | str]]:
    found = []
    for mount in ("/", "/home", "/boot"):
        path = Path(mount)
        if not path.is_mount() and mount != "/":
            continue
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        found.append(
            {
                "mount": mount,
                "total_gb": round(usage.total / 1024**3, 1),
                "free_gb": round(usage.free / 1024**3, 1),
                "used_pct": round(100 * usage.used / usage.total) if usage.total else 0,
            }
        )
    return found


def _network() -> str:
    for argv in (
        ["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"],
        ["ip", "-brief", "address"],
        ["ifconfig", "-a"],
    ):
        if output := _capture(argv):
            return _truncate(output, 800)
    return "unknown"


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------


def run_command(args: RunCommand) -> ToolResult:
    """Execute a shell command; returns stdout, stderr, and exit code."""
    try:
        proc = subprocess.run(
            args.cmd,
            shell=True,
            executable=shutil.which("bash") or "/bin/sh",
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            cwd=Path.home(),
        )
    except subprocess.TimeoutExpired:
        return ToolResult(
            content=f"Command timed out after {COMMAND_TIMEOUT_SECONDS}s and was killed.",
            exit_code=124,
            is_error=True,
            summary=f"timed out after {COMMAND_TIMEOUT_SECONDS}s",
        )
    except OSError as exc:
        return ToolResult(
            content=f"Could not run the command: {exc}",
            exit_code=None,
            is_error=True,
            summary=str(exc),
        )

    parts = [f"exit_code: {proc.returncode}"]
    if proc.stdout.strip():
        parts.append(f"stdout:\n{proc.stdout.rstrip()}")
    if proc.stderr.strip():
        parts.append(f"stderr:\n{proc.stderr.rstrip()}")
    if not proc.stdout.strip() and not proc.stderr.strip():
        parts.append("(no output)")

    lines = (proc.stdout or proc.stderr).strip().splitlines()
    summary = f"exit {proc.returncode}, {len(lines)} line{'s' if len(lines) != 1 else ''}"

    return ToolResult(
        content=_truncate("\n".join(parts)),
        exit_code=proc.returncode,
        is_error=proc.returncode != 0,
        summary=summary,
    )


def read_file(args: ReadFile) -> ToolResult:
    """Return file contents, size-capped."""
    path = Path(args.path).expanduser()
    try:
        text = path.read_text(errors="replace")
    except IsADirectoryError:
        listing = "\n".join(sorted(p.name for p in path.iterdir()))
        return ToolResult(content=f"{path} is a directory:\n{_truncate(listing)}", summary="directory listing")
    except OSError as exc:
        return ToolResult(content=f"Could not read {path}: {exc}", is_error=True, summary=str(exc))

    return ToolResult(
        content=_truncate(text, MAX_FILE_CHARS),
        summary=f"read {len(text)} chars from {path}",
    )


def write_file(args: WriteFile) -> ToolResult:
    """Write a file, backing the original up first. Safety rule 4."""
    path = Path(args.path).expanduser()
    backup: Path | None = None

    if path.exists():
        try:
            BACKUP_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            flattened = str(path).lstrip("/").replace("/", "_")
            backup = BACKUP_DIR / f"{stamp}-{flattened}"
            shutil.copy2(path, backup)
        except OSError as exc:
            return ToolResult(
                content=f"Refusing to write {path}: could not back up the original ({exc}).",
                is_error=True,
                summary="backup failed, nothing written",
            )

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args.content)
    except OSError as exc:
        return ToolResult(content=f"Could not write {path}: {exc}", is_error=True, summary=str(exc))

    note = f"backed up to {backup}" if backup else "new file"
    return ToolResult(
        content=f"Wrote {len(args.content)} chars to {path} ({note}).",
        summary=f"wrote {path} ({note})",
    )


def get_system_info(args: GetSystemInfo) -> ToolResult:
    """One-shot snapshot: CPU, RAM, disks, network, distro."""
    facts = machine_facts()
    memory = memory_gb()
    disk_lines = "\n".join(
        f"  {d['mount']}: {d['free_gb']}GB free of {d['total_gb']}GB ({d['used_pct']}% used)"
        for d in disks()
    )
    uptime = _capture(["uptime"]) or "unknown"

    report = f"""distro: {facts['distro']}
kernel: {facts['kernel']} ({facts['arch']})
hostname: {facts['hostname']}
init: {facts['init']}
package manager: {facts['pkg']}
cpu: {_cpu_model()} ({os.cpu_count()} threads)
memory: {memory['total_gb']}GB total, {memory['available_gb']}GB available
disks:
{disk_lines or '  unknown'}
network:
{_network()}
uptime: {uptime}"""

    return ToolResult(content=_truncate(report), summary="collected system snapshot")


def search_logs(args: SearchLogs) -> ToolResult:
    """journalctl/dmesg grep helper."""
    pattern = re.compile(re.escape(args.query), re.IGNORECASE)

    if shutil.which("journalctl"):
        argv = ["journalctl", "--no-pager", "-n", "2000"]
        argv += ["--since", args.since] if args.since else ["-b"]
        source = "journalctl"
    elif shutil.which("log") and platform.system() == "Darwin":
        argv = ["log", "show", "--style", "syslog", "--last", args.since or "1h"]
        source = "log show"
    elif shutil.which("dmesg"):
        argv = ["dmesg"]
        source = "dmesg"
    else:
        return ToolResult(
            content="No system log tool found (looked for journalctl, log, dmesg).",
            is_error=True,
            summary="no log source",
        )

    output = _capture(argv, timeout=30)
    if output is None:
        return ToolResult(
            content=f"{source} produced no output — it may need elevated privileges.",
            is_error=True,
            summary=f"{source} unavailable",
        )

    hits = [line for line in output.splitlines() if pattern.search(line)]
    if not hits:
        return ToolResult(
            content=f"No lines matching {args.query!r} in {source}.",
            summary=f"0 matches in {source}",
        )

    body = "\n".join(hits[-200:])
    return ToolResult(
        content=_truncate(f"{len(hits)} matching lines in {source} (last 200 shown):\n{body}"),
        summary=f"{len(hits)} matches in {source}",
    )


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------


def register_all(registry: ToolRegistry) -> ToolRegistry:
    registry.register(
        ToolSpec(
            name="run_command",
            description=(
                "Run a shell command on this machine and get stdout, stderr, and the exit "
                "code. Every command is classified and may require the user's confirmation."
            ),
            input_model=RunCommand,
            handler=run_command,
            review=lambda args, gate: gate.review_command(args.cmd, args.reason),
            label=lambda args: args.cmd,
        )
    )
    registry.register(
        ToolSpec(
            name="read_file",
            description="Read a file from this machine. Size-capped.",
            input_model=ReadFile,
            handler=read_file,
        )
    )
    registry.register(
        ToolSpec(
            name="write_file",
            description=(
                "Write a file on this machine. The original is always backed up first."
            ),
            input_model=WriteFile,
            handler=write_file,
            review=lambda args, gate: gate.review_write(args.path, args.reason),
            label=lambda args: f"write_file {args.path}",
        )
    )
    registry.register(
        ToolSpec(
            name="get_system_info",
            description=(
                "Snapshot of this machine: distro, kernel, CPU, memory, disks, network, "
                "package manager, init system."
            ),
            input_model=GetSystemInfo,
            handler=get_system_info,
        )
    )
    registry.register(
        ToolSpec(
            name="search_logs",
            description="Search the system log (journalctl, or dmesg / log show) for a string.",
            input_model=SearchLogs,
            handler=search_logs,
        )
    )
    return registry
