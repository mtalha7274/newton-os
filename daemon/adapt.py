"""First-boot hardware adaptation.

Collects what this machine is, asks the model to write a hardware manifest and
a fix plan, and lets the plan run through the normal safety gate. The manifest
lands at ~/.newton-os/hardware.yaml and is injected into the system prompt of every
later session, so the AI permanently knows the ship it is flying.

Runs once: the presence of hardware.yaml is the marker.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import yaml

from daemon import config as cfg

MAX_PROBE_CHARS = 4_000
MAX_HARDWARE_CHARS = 8_000

HARDWARE_PATH = cfg.STATE_DIR / "hardware.yaml"


@dataclass(frozen=True)
class Probe:
    label: str
    argv: list[str]


#: dmidecode needs root; it is invoked through sudo like every other privileged
#: read, and simply reports nothing when that is unavailable.
PROBES: tuple[Probe, ...] = (
    Probe("PCI devices and kernel drivers", ["lspci", "-k"]),
    Probe("USB devices", ["lsusb"]),
    Probe("System identity", ["sudo", "-n", "dmidecode", "-t", "system", "-t", "baseboard"]),
    Probe("Kernel errors and warnings", ["dmesg", "--level=err,warn"]),
    Probe("Missing firmware", ["journalctl", "-b", "-p", "warning", "--no-pager", "-g", "firmware"]),
)

ADAPT_TASK = """This is the machine's first boot and you are meeting the hardware \
for the first time.

Do two things, in order:

1. Call write_file to create {path}. It must be valid YAML describing what you \
can actually see in the snapshot below — model, cpu, gpu, wifi, ethernet, \
audio, storage, and a `quirks` list for anything broken, missing, or unusual. \
Record only what the snapshot supports; never invent a device name or a driver.

2. Fix what is genuinely broken. Missing firmware and unloaded drivers are worth \
fixing; cosmetic warnings are not. Install through the package manager, one \
command at a time, each with a reason. If nothing is broken, do nothing.

Then tell the user in plain language what this machine is, what you fixed, and \
what is unsupported. Keep it to a few lines.

Hardware snapshot:
{snapshot}"""


def _run_probe(probe: Probe, timeout: int = 20) -> str | None:
    """Return a probe's output, or None when the tool is missing or fails."""
    if not shutil.which(probe.argv[0]):
        return None
    try:
        proc = subprocess.run(probe.argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    output = proc.stdout.strip()
    if not output:
        return None
    if len(output) > MAX_PROBE_CHARS:
        dropped = len(output) - MAX_PROBE_CHARS
        output = f"{output[:MAX_PROBE_CHARS]}\n[... {dropped} more characters truncated ...]"
    return output


def collect_snapshot(probes: tuple[Probe, ...] = PROBES) -> str:
    """One bounded text blob describing the hardware, skipping absent tools."""
    sections = []
    for probe in probes:
        output = _run_probe(probe)
        if output:
            sections.append(f"## {probe.label}\n{output}")
    if not sections:
        return "No hardware probes were available on this machine."
    return "\n\n".join(sections)


def build_task(snapshot: str, path: Path | None = None) -> str:
    return ADAPT_TASK.format(path=path or HARDWARE_PATH, snapshot=snapshot)


def has_adapted(path: Path | None = None) -> bool:
    return (path or HARDWARE_PATH).exists()


def load_hardware_context(path: Path | None = None) -> str | None:
    """The hardware manifest as prompt text, or None if absent or unusable.

    A corrupt manifest must never stop a session starting — the machine still
    boots and the AI simply does not know the hardware yet.
    """
    path = path or HARDWARE_PATH
    try:
        raw = path.read_text()
    except OSError:
        return None
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict) or not parsed:
        return None
    text = yaml.safe_dump(parsed, sort_keys=False).strip()
    if len(text) > MAX_HARDWARE_CHARS:
        text = text[:MAX_HARDWARE_CHARS]
    return text


def run_adapt(agent, ui, path: Path | None = None) -> bool:
    """Run the adapt sequence. Returns True if it ran, False if already done.

    Never raises: a machine that cannot adapt must still reach a chat prompt.
    """
    path = path or HARDWARE_PATH
    if has_adapted(path):
        return False

    ui.info("")
    ui.info("[bold]First boot.[/] Looking at what this machine is made of…")
    snapshot = collect_snapshot()
    try:
        agent.send(build_task(snapshot, path))
    except Exception as exc:  # adaptation is best-effort; the REPL still opens
        ui.warn(f"adaptation did not finish: {exc}")
        return True
    if not has_adapted(path):
        ui.warn(f"no hardware manifest was written to {path}")
    return True
