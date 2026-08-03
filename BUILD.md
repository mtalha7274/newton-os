# Build system

How the ISO gets built and how to check it works.

## What the ISO does on boot

```
tty1  autologin as `ai`
        └─ ai-shell
             ├─ newton-os-netsetup   wifi wizard — plain nmcli, no LLM
             ├─ newton --adapt       provider/key wizard → hardware adapt → chat
             └─ on exit: bash        `newton` re-enters the agent, `exit` logs out
tty2  plain login, root, no password — the recovery hatch
```

newton is run, not exec'd — quitting it (`/quit`, Ctrl-D) lands you in a normal
bash shell on tty1 itself, not straight back into a fresh agent. That shell has
`/opt/newton-os/venv/bin` on `PATH`, so typing `newton` returns to the agent and
`exit` is what actually logs out and lets autologin start a clean session.

## Files

| File | Does |
| --- | --- |
| [build.sh](build.sh) | One command → an ISO in `dist/` |
| [test.sh](test.sh) | Boots the newest ISO in QEMU |
| [iso/](iso/) | The Newton OS archiso profile |
| [docker/Dockerfile.archiso](docker/Dockerfile.archiso) | x86_64 Arch + archiso |
| [docker/entrypoint.sh](docker/entrypoint.sh) | Runs inside that container |
| [docker/bake-daemon.sh](docker/bake-daemon.sh) | Builds the daemon venv into the airootfs |
| [TESTING.md](TESTING.md) | Manual checklist for a booted ISO |
| [PHASE2_PLAN.md](PHASE2_PLAN.md) | Phase 2 task list |

## Why a container

archiso only runs on Arch, you are on macOS, and the ISO is x86_64 while your
Mac is arm64 — so the build runs in an **emulated** Arch container. Correct, but
slow.

```
./build.sh
   └─ docker run --privileged --platform linux/amd64
        ├─ ./iso  → /profile      the profile
        ├─ ./dist → /out          where the ISO lands
        ├─ .      → /src          the repo, for the venv
        └─ pacman + pip caches    named volumes, so a retry re-downloads nothing
             │
             └─ copy /profile → /tmp/profile, patch pacman.conf,
                bake the venv, run mkarchiso, chown the ISO back to you
```

The profile is copied before building, so the emulation workarounds never touch
your repo — `iso/` stays valid on a real Arch machine.

## Commands

```sh
./build.sh                 # build the ISO into dist/
./build.sh --init-releng   # seed iso/ with the stock Arch profile
./build.sh --shell         # root shell in the build container
./build.sh --rebuild-image # force-rebuild the builder image

./test.sh                  # boot newest dist/*.iso
./test.sh --fresh          # wipe the scratch disk first (clean first boot)
./test.sh --installed      # boot the disk, to test installed mode
./test.sh --uefi           # UEFI instead of BIOS
./test.sh --serial         # console in this terminal — paste works here
```

The VM gets 4 GB, 2 cores, user-mode networking, and a 20 GB qcow2 scratch disk
at `dist/test-disk.qcow2`, created on demand.

## Test it yourself

**1. The build** — verified, ~10 min:

```sh
./build.sh && file dist/*.iso
```

Expect `ISO 9660 ... (bootable)`, ~1.5 GB, owned by you rather than root.

**2. The VM** — QEMU 11.0.3 installed:

```sh
./test.sh --serial --fresh    # for entering an API key
./test.sh --fresh             # window, for the tty2 test
```

Then walk [TESTING.md](TESTING.md).

Boot is slow with no x86 acceleration: minutes is normal, fifteen is a bug.
Release the mouse with `Ctrl-Alt-G`, switch TTYs with `Ctrl-Alt-2`.

**The QEMU window has no clipboard** — that needs SPICE and a guest agent, which
a text-only distro should not carry. To paste an API key, use `--serial`: the
guest console lands in your terminal, where paste, scrollback and your own font
all work. Quit it with `Ctrl-A` then `X`. The window is only needed for the tty2
test, since serial has no virtual terminals.

**3. The daemon:**

```sh
.venv/bin/pytest -q     # 224 passed
```

## Gotchas

Six things broke during setup. All fixed, all worth not rediscovering:

1. **pacman's seccomp sandbox** can't start under emulation → `DisableSandbox`.
2. **That directive must land in `[options]`.** Appended to the end of
   `pacman.conf` it falls inside the last repo section, is ignored silently, and
   pacman hangs on sync looking merely slow. Cost 24 minutes.
3. **Docker's DNS** drops mirror lookups → `--dns 1.1.1.1 --dns 8.8.8.8`.
4. **pacman's stall detector** trips on emulated throughput. `mkarchiso` runs
   pacstrap itself and takes no pacman flags, so `DisableDownloadTimeout` has to
   be a config option, not a command-line one.
5. **pip backtracks into source tarballs** when flaky DNS costs it a wheel's
   metadata, then tries to compile aiohttp for hours. `--only-binary :all:`
   makes a blip fail fast and retry.
6. **mkarchiso copies airootfs with `--no-preserve=mode`.** Anything executable
   on the booted system needs a `file_permissions` entry in `profiledef.sh` or
   it arrives as 0644 — this silently cost the venv its entry points, and the
   ISO still built clean.

If a build dies, just re-run it: the cache volumes mean nothing re-downloads.
Check the log for `Operation too slow` before blaming emulation.

## State

- `dist/newton-os-2026.08.03-x86_64.iso` — 1.5 GB, 437 packages
- `iso/` — `ai` user, autologin, NetworkManager, 268 MB baked venv
- QEMU 11.0.3 — installed

Verified by chrooting into the ISO's own filesystem with the network off:
`newton --version` runs, and litellm, textual, rich, pydantic and `daemon.adapt`
all import. Everything in [PHASE2_PLAN.md](PHASE2_PLAN.md) is implemented except
§2.7 and §2.8, which need a booted machine.
