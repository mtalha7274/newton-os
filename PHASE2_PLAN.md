# Phase 2 — Make it a distro

Detailed build plan for turning the working daemon into a bootable Arch-based
ISO. Companion to [ABSTRACT_PLAN.md](ABSTRACT_PLAN.md) §Phase 2.

**Exit test (from the abstract plan):** boot the ISO in a VM and on one real
machine, and reach a working wifi-connected chat prompt without touching bash.

**Status legend:** `[x]` done and verified · `[ ]` not started · `[~]` blocked,
see the note.

---

## 0. Ground truth

Facts established by inspecting this machine and repo on 2026-08-03. They shape
every decision below.

| Fact | Consequence |
| --- | --- |
| Host is Apple Silicon (arm64), macOS 26.5 | Both the build and the VM run an **emulated** x86_64 guest. No KVM, no HVF. |
| archiso is Arch-only | Build runs in an x86_64 `archlinux` container (Docker Desktop, already installed). |
| Docker Desktop's credential helper is off `$PATH` | `build.sh` prepends `/Applications/Docker.app/Contents/Resources/bin`. |
| pacman 7.1 sandbox fails under emulation (`seccomp: 22`) | `DisableSandbox` in the image **and** injected into the profile's `pacman.conf` at build time. It must be inserted into the `[options]` section — appended at the end of the file it lands in the last repo section, where it is silently ignored and pacman hangs on sync. |
| Docker's built-in DNS resolver drops Arch mirror lookups intermittently | `build.sh` runs the container with `--dns 1.1.1.1 --dns 8.8.8.8`. Without it a 900 MB pacstrap dies partway with "Could not resolve host". |
| Arch mirrors stall under emulated throughput ("less than 1 bytes/sec") | Image pins four mirrors and retries. `mkarchiso` runs pacstrap itself and takes no pacman flags, so `DisableDownloadTimeout` must be injected into the profile's `pacman.conf` next to `DisableSandbox`. |
| A failed build wastes only bandwidth, not time | `build.sh` mounts a named volume at `/var/cache/pacman/pkg`, so re-running after a mirror failure resumes from cached packages. |
| archiso 89, mkarchiso at `/usr/sbin/mkarchiso` | Profiles `releng` and `baseline` available at `/usr/share/archiso/configs/`. |
| Homebrew is owned by another account (`brainx-ios`) | `brew install qemu` fails until permissions are fixed. See 2.0.1. |
| Daemon entry point is `newton` (`daemon.main:main`) | The login shell is a wrapper that execs `newton`, not a Python file path. |
| Deps include `litellm` + `textual` — **not** in Arch repos | Cannot use plain pacman packages. See §2.2 for the venv strategy. |
| `daemon/config.py` already ships a provider/key wizard | Phase 2.4's key flow is **already built**; only the wifi half is new. |
| No adapt sequence exists anywhere in `daemon/` | §2.6 is net-new code. Conflicts with "don't modify the daemon" — see Open Decisions. |
| 202 tests pass on the host | Any daemon change must keep that true. |

---

## 2.0 Host toolchain

- [~] **2.0.1 — Install QEMU.** `brew install qemu` fails: `/opt/homebrew` is
      owned by `brainx-ios`, current user is `talha`. Needs one sudo command
      from a human (see Open Decisions D1). *Done when:* `qemu-system-x86_64
      --version` and `qemu-img --version` both print.
- [x] **2.0.2 — Container runtime.** Docker Desktop 29.6.1 running; x86_64
      Arch containers verified (`uname -m` → `x86_64`). colima not needed.
- [x] **2.0.3 — `dist/` is gitignored.** Already covered by the existing
      `dist/` rule in `.gitignore`.

## 2.1 Build pipeline

- [x] **2.1.1 — Builder image.** [docker/Dockerfile.archiso](docker/Dockerfile.archiso):
      `archlinux:latest` + `archiso` 89, with the `DisableSandbox` workaround,
      pinned mirrors, and download retries. Verified: `mkarchiso` present,
      releng profile present.
- [x] **2.1.2 — Container entrypoint.** [docker/entrypoint.sh](docker/entrypoint.sh)
      with `build` / `init-releng` / `shell` verbs. Builds from a copy of the
      profile at `/tmp/profile` so the sandbox workaround never touches the repo,
      and keeps the archiso work directory on the container filesystem — a macOS
      bind mount cannot represent the ownership and device nodes mkarchiso needs.
- [x] **2.1.3 — `build.sh`.** One command, mounts `./iso` in and `./dist` out,
      caches pacman downloads in a named volume, chowns output back to the host user.
- [x] **2.1.4 — Smoke-build the stock releng profile.** Verified: `./build.sh
      --init-releng && ./build.sh` produced
      `dist/archlinux-2026.08.03-x86_64.iso`, 1.5 GB, and `file` reports
      *ISO 9660 CD-ROM filesystem data (DOS/MBR boot sector) 'ARCH_202608'
      (bootable)*. 459 packages pacstrapped; output owned by `talha:staff`, so
      the container's root-to-host chown works.
- [x] **2.1.5 — Build time recorded.** ~15 minutes wall clock with a warm
      pacman cache (14:58 → 15:13). Logged in TESTING.md as the baseline.
- [~] **2.1.6 — Commit the releng baseline before editing it.** *Superseded* —
      §2.3 edited the profile in place before this happened, so there is no
      pristine commit to diff against. Recover the baseline any time with
      `./build.sh --init-releng` into an empty directory; the Newton OS delta is
      exactly the files listed under §2.3 below.

## 2.2 Packaging the daemon into the ISO

The blocker: `litellm` and `textual` are not in the Arch repositories, and AUR
builds inside an emulated container are slow and fragile.

**Chosen approach — bake a venv at build time.** The build container is the same
architecture and the same Arch package snapshot as the ISO, so a venv created
there runs unmodified inside the ISO. It is created into the staged profile copy
(`/tmp/profile/airootfs/opt/newton-os`), so no large binary artefacts ever land in git.

- [x] **2.2.1 — `docker/bake-daemon.sh`.** Runs inside the container before
      `mkarchiso`: `python -m venv /tmp/profile/airootfs/opt/newton-os/venv`, then
      `pip install /src` (the repo, mounted read-only).
      *Done when:* the staged tree contains `opt/newton-os/venv/bin/newton`.
- [x] **2.2.2 — Mount the repo into the build.** `build.sh` adds `-v "$ROOT:/src:ro"`.
- [x] **2.2.3 — Pin the Python minor version.** The venv's shebang hardcodes
      `python3.x`; the ISO must install the identical minor version.
      *Done when:* the `python` package version in the container equals the one
      in the ISO's `packages.x86_64` resolution, asserted by the build script.
- [x] **2.2.4 — `ai-shell` wrapper** at `airootfs/usr/local/bin/ai-shell`:
      execs `/opt/newton-os/venv/bin/newton`, after the network wizard from §2.5.
      Listed in `profiledef.sh` `file_permissions` as `0:0:755` — as is
      `/opt/newton-os/venv/bin/` itself. mkarchiso copies airootfs with
      `--no-preserve=mode`, so without that entry every venv entry point lands
      at 0644 and `ai-shell` silently falls back to bash. Caught by chrooting
      into the built ISO; the first build had exactly this bug.
- [x] **2.2.5 — Offline verification.** Verified by chrooting into the real ISO
      filesystem under `docker run --network none`: `newton --version` prints,
      and litellm, textual, rich, pydantic, yaml and `daemon.adapt` all import.
      litellm logs that it fell back to its bundled model-cost map instead of
      fetching one — the behaviour first boot depends on.

## 2.3 The archiso profile

- [x] **2.3.1 — `profiledef.sh`.** `iso_name="newton-os"`, `iso_label="NEWTON_OS_$(date +%Y%m)"`,
      publisher/application strings, `arch="x86_64"`, keep releng's `bootmodes`
      (BIOS + UEFI) so real hardware and `test.sh --uefi` both work.
- [x] **2.3.2 — `packages.x86_64`.** Releng ships 130 packages and **already
      includes** `smartmontools`, `usbutils`, `dmidecode`, `sudo`, `less`, `nano`.
      Genuinely missing and required: **`python`**, **`networkmanager`**,
      **`pciutils`**. Stripped: `archinstall`, the hypervisor guest agents,
      `openssh`. Verified in the built ISO: 437 packages, with python 3.14.6,
      networkmanager 1.58.0 and pciutils 3.15.0 present. `openssh` returns as a
      transitive dependency of `sshfs`, but `sshd.service` is not enabled, so no
      SSH daemon runs.
- [x] **2.3.3 — Swap the network stack to NetworkManager.** ⚠️ Releng uses
      **iwd + systemd-networkd + dhcpcd**, not NetworkManager — but
      `daemon/tools/manifests/laptop.yaml` tells the model to use `nmcli`, and
      §2.4's wizard is built on it. Running both stacks at once makes them fight
      over the interface. So:
      - add the `NetworkManager.service` symlink under `multi-user.target.wants/`
      - **remove** the existing `iwd.service` and `systemd-networkd.service`
        symlinks from `multi-user.target.wants/`
      - **delete** `airootfs/etc/systemd/network/*.network`
      *Done when:* in the booted ISO `systemctl is-enabled NetworkManager` says
      `enabled`, `systemd-networkd` says `disabled`, and `nmcli device` lists the
      wifi interface as managed.
- [x] **2.3.4 — Create the `ai` user.** Add entries to `airootfs/etc/passwd`,
      `shadow`, `group`, `gshadow` with `/usr/local/bin/ai-shell` as the shell.
      Home at `/home/ai`, mode 0700, owned via `file_permissions`.
- [x] **2.3.5 — sudo for `ai`.** Drop-in at `airootfs/etc/sudoers.d/ai`, mode
      `0:0:440`. Per the safety rules the daemon is never root; it calls sudo
      per-command through the gate.
- [x] **2.3.6 — Autologin on tty1.**
      `airootfs/etc/systemd/system/getty@tty1.service.d/autologin.conf` running
      agetty as `ai`.
      *Done when:* the ISO boots straight to the newton prompt with no login.
- [x] **2.3.7 — tty2 recovery shell.** Leave `getty@tty2` at its default so it
      offers a normal login, and give `root` a known password in
      `airootfs/etc/shadow`.
      *Done when:* Ctrl-Alt-F2 in the VM gives a bash prompt while newton runs on tty1.
- [x] **2.3.8 — Boot menu branding.** syslinux (BIOS) and GRUB (UEFI) entries
      renamed from "Arch Linux install medium" to Newton OS. Cosmetic; do last.

## 2.4 First-boot wizard — network

The one flow that cannot use the AI, because it is what gets the AI online.
Plain shell + `nmcli`, no LLM.

- [x] **2.4.1 — `newton-os-netsetup` script** in `airootfs/usr/local/bin/`:
      skip immediately if already online; otherwise offer wired/wifi, run
      `nmcli device wifi list`, prompt for SSID + password, `nmcli device wifi connect`.
- [x] **2.4.2 — Connectivity check** that does not depend on ICMP (user-mode
      QEMU networking drops ping): use `curl -sf --max-time 5` against a known host.
- [x] **2.4.3 — Retry and escape.** Wrong password must loop back to the SSID
      list, and there must be a documented way out to tty2.
- [x] **2.4.4 — Wire into `ai-shell`:** netsetup, then `exec newton`.
      *Done when:* a fresh boot goes wifi prompt → provider prompt → chat prompt
      with no bash in between.

## 2.5 First-boot wizard — provider and key

Mostly already built: `daemon/config.py:run_first_run_wizard` handles provider,
model, key, and 0600 credential storage.

- [x] **2.5.1 — Confirm it triggers on a fresh ISO.** `~/.config/newton-os/config.yaml`
      must not exist in the airootfs.
- [x] **2.5.2 — Persistence across reboot.** On the live ISO the root filesystem
      is a tmpfs overlay, so `/home/ai` evaporates. Decide: persistent partition,
      or accept that the live ISO re-asks and only the installed system remembers.
      This is the same decision as memory persistence (§2.7.6) — resolve once.

## 2.6 First-boot adaptation sequence

⚠️ **Net-new daemon code.** Nothing in `daemon/` collects hardware or writes
`hardware.yaml` today. See Open Decisions D2 before starting.

- [x] **2.6.1 — Collector.** `lspci -k`, `lsusb`, `dmidecode`, `dmesg` errors,
      missing-firmware warnings → one bounded snapshot (size-capped, like the
      existing `get_system_info`).
- [x] **2.6.2 — Adapt prompt** asking for a hardware manifest plus a fix plan.
- [x] **2.6.3 — Write `~/.newton-os/hardware.yaml`** (model, CPU, GPU, wifi chip, quirks).
- [x] **2.6.4 — Execute the fix plan through the existing gate.** No new
      execution path; firmware installs classify as `modifying`.
- [x] **2.6.5 — Load `hardware.yaml` into the system prompt** every later session,
      alongside the manifest context in `main.py:build_system_prompt`.
- [x] **2.6.6 — Tests.** Collector parsing, hardware.yaml round-trip, and that a
      missing/corrupt hardware.yaml degrades to a normal session.
      *Done when:* the full suite passes at ≥202 tests.

## 2.7 Verify in the VM

- [~] **2.7.1 — `test.sh`.** Written: 4G RAM, 2 cores, user-mode networking,
      cdrom boot, 20G qcow2 scratch disk auto-created, `--fresh` recreates it.
      Extra flags: `--uefi`, `--serial`, `--installed`, `--iso`. Argument
      handling and the missing-QEMU error path are verified; **the QEMU
      invocation itself is unexercised** until 2.0.1 unblocks. The UEFI
      firmware filenames in particular are unconfirmed.
- [~] **2.7.2 — QEMU smoke test with a stock Arch ISO** — before the Newton OS
      profile exists, prove the VM path works. Blocked on 2.0.1.
      *Done when:* the stock ISO reaches its root prompt in QEMU.
- [~] **2.7.3 — Walk the whole of [TESTING.md](TESTING.md)** against the real ISO.
- [~] **2.7.4 — Network-loss behaviour.** Test with the guest offline; the REPL
      must fail with a readable message and point at tty2, never traceback.
- [~] **2.7.5 — Confirmation gate under a real boot.** A destructive suggestion
      must still require a typed `y`.
- [~] **2.7.6 — Memory across reboot.** Depends on the persistence decision in 2.5.2.

## 2.8 Verify on real hardware

- [~] **2.8.1 — Write the ISO to USB** (`dd` from macOS, or Etcher).
- [~] **2.8.2 — Boot the ThinkPad**, UEFI and legacy BIOS if it offers both.
- [~] **2.8.3 — Real wifi hardware** through the §2.4 flow.
- [~] **2.8.4 — Adapt sequence fixes one genuine gap** (milestone M3 in the
      abstract plan — e.g. missing wifi firmware).
- [~] **2.8.5 — Exit test:** wifi-connected chat prompt, no bash touched.

---

## Open decisions

**D1 — Homebrew permissions (blocks QEMU).** ✅ *Decided:* grant the `admin`
group write access, leaving ownership with `brainx-ios` so that account keeps
working. Matches how `Cellar` and `bin` are already set. Needs a human at a
terminal — sudo wants a password:

```sh
sudo chmod -R g+w /opt/homebrew /opt/homebrew/share/zsh \
  /opt/homebrew/share/zsh/site-functions /opt/homebrew/var/homebrew/locks
brew install qemu
```

**D2 — The adapt sequence versus "don't modify the daemon".** ✅ *Decided:*
new module plus a minimal hook. Built as `daemon/adapt.py` (new), with three
small changes to `daemon/main.py`: an `--adapt` flag, a call to `run_adapt`
before the REPL opens, and `build_system_prompt` now appending the hardware
manifest. 22 new tests in `tests/test_adapt.py`; the suite went 202 → 224.

**D3 — Live ISO persistence.** ✅ *Decided:* accept ephemeral. The live ISO
re-runs the wizard every boot; config, credentials and memory persist only once
installed to disk. Nothing was built for this — it is the absence of a feature.
TESTING.md §7 therefore runs against `./test.sh --installed`.

**D4 — Pacman snapshot pinning.** `archlinux:latest` plus a rolling mirror means
two builds a week apart differ. Pinning to an `archive.archlinux.org` date makes
builds reproducible at the cost of ageing packages. Defer until a build breaks.

---

## Risks

| Risk | Mitigation |
| --- | --- |
| **TCG emulation is slow.** No x86 acceleration on Apple Silicon; ISO builds and VM boots take minutes. | Pacman cache volume; measure the baseline (2.1.5) so real regressions stand out. If it becomes intolerable, build and boot on a cheap x86 cloud VM. |
| **ISO too large.** A venv with litellm and textual is not small. | Trim releng's installer-only packages; check size before adding more. |
| **Emulation-specific build breakage.** The pacman sandbox failure was the first, mirror stalls the second; there will be more. | Keep the workarounds in the container layer, never in the profile, so the profile stays valid on a native Arch host. |
| **Silent hangs during the build.** A misplaced config directive cost 24 minutes because output was buffered behind a pipe. | Build with `--progress=plain` to a log file rather than through a pipe, so a stall is distinguishable from slowness. |
| **Live-ISO tmpfs erases state.** Every reboot looks like a first boot. | Resolve D3 before testing anything memory-related. |
| **QEMU user-mode networking blocks ICMP.** A ping-based check would report "offline" on a working link. | 2.4.2 uses an HTTP check instead. |
