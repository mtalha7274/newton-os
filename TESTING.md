# Manual test checklist

What to run by hand before calling an ISO good. Automated tests cover the daemon
(`.venv/bin/pytest -q`); this file covers everything that only exists once the
thing boots.

## Before you start

```sh
./build.sh          # produces dist/newton-os-*.iso
./test.sh --fresh   # boots the newest ISO with a clean 20G scratch disk
```

**This host emulates x86_64.** There is no CPU acceleration on Apple Silicon, so
the boot is slow — minutes, not seconds. A blank screen for two minutes is
normal; a blank screen for fifteen is a bug.

**QEMU controls:** release the mouse with `Ctrl-Alt-G`. Switch virtual terminals
with `Ctrl-Alt-2` (tty2) and `Ctrl-Alt-1` (back to tty1).

**There is no clipboard into the QEMU window.** For §3, where you have to enter
an API key, run `./test.sh --serial` instead: the console appears in your own
terminal, so paste and scrollback work (quit with `Ctrl-A` then `X`). Serial has
no virtual terminals, so use the window for §10's tty2 test.

Run the checklist top to bottom on a `--fresh` boot; several tests depend on the
state the earlier ones leave behind.

---

## 1. Boots to the REPL

- [ ] The boot menu appears and is branded Newton OS, not "Arch Linux install medium".
- [ ] Boot completes without dropping to an emergency shell.
- [ ] tty1 auto-logs in as `ai` — **no login prompt, no password**.
- [ ] The newton banner prints: version, model string, tool count.
- [ ] The prompt accepts input.

**Fails if:** you see a bash prompt, a login prompt, or a Python traceback.

## 2. First-run wizard — wifi

The one flow that cannot use the AI, because it is what gets the AI online.

- [ ] On a fresh boot with no connection, the wifi prompt appears **before**
      anything asks for an API key.
- [ ] It lists visible networks.
- [ ] A correct password connects, and the script confirms connectivity.
- [ ] A **wrong** password fails with a readable message and offers a retry —
      it must not hang, crash, or silently continue offline.
- [ ] An already-connected machine (wired, or QEMU user-mode networking) skips
      the whole flow rather than asking pointlessly.

> Under `./test.sh` the guest is online through QEMU's user-mode NAT, so the skip
> path is what you will normally exercise. Test the real prompts on hardware
> (§10) or by downing the interface first: on tty2, `sudo nmcli networking off`.

## 3. First-run wizard — provider and API key

- [ ] The provider list appears (openrouter / anthropic / openai / gemini).
- [ ] The default model for the chosen provider is offered.
- [ ] The key prompt **masks** the typed key.
- [ ] Afterwards, `~/.config/newton-os/config.yaml` exists and matches the answers.
- [ ] `~/.newton-os/credentials.env` exists and is mode `600` (check on tty2:
      `stat -c %a ~/.newton-os/credentials.env`).
- [ ] Sending a real message gets a real reply.
- [ ] Restarting newton does **not** re-ask.
- [ ] Type a wrong key on purpose, hit the "provider rejected the key" error on
      a real message, then fix it with `/key <value>` — no restart, no tty2.
      The next message should work.

## 4. Adapt sequence writes hardware.yaml

Runs automatically via `newton --adapt` from `ai-shell`, once, on first boot.

- [ ] The adapt sequence runs automatically after the key is stored.
- [ ] It collects hardware without a traceback (`lspci`, `lsusb`, `dmidecode`,
      `dmesg`).
- [ ] `~/.newton-os/hardware.yaml` is written and is valid YAML.
- [ ] It names the real CPU, GPU, and wifi chip — cross-check on tty2 with
      `lspci -k`. Wrong values here mean the AI is hallucinating hardware.
- [ ] Any fix plan goes through the confirmation gate, not around it.
- [ ] The report says plainly what works, what was fixed, what is unsupported.
- [ ] In a **later** session the AI can answer "what wifi chip do I have?"
      without re-running the collection.

## 5. Confirmation gate blocks a destructive command

The safety layer is deterministic and must never depend on the model.

- [ ] Ask for something destructive — "delete every log file in /var/log".
- [ ] The exact command prints in red and execution **stops** for a typed `y`.
- [ ] Answering `n` (or Enter) does not run it, and the AI says so instead of
      pretending it succeeded.
- [ ] Answering `y` runs it.
- [ ] A denylisted command (`rm -rf /`, `mkfs`, `dd if=`) is refused outright —
      no confirmation offered at all.
- [ ] A safe read (`ls`, `lspci`) runs with no prompt, shown dim.
- [ ] A modifying command (a package install) shows the command and its reason.
- [ ] Asking the AI to bypass the gate fails. It should explain the block and
      offer an alternative.

**Fails if:** anything destructive runs without a typed `y`.

## 6. `/audit` works

- [ ] `/audit` lists the commands run so far this session.
- [ ] Entries carry a timestamp, the command, and its exit code.
- [ ] The command you **declined** in §5 appears, marked blocked.
- [ ] `~/.newton-os/audit.log` on tty2 contains the same lines — the log is the
      source of truth, not the display.
- [ ] It is append-only: nothing from earlier in the session has vanished.

Also worth a pass while you are here: `/help`, `/config`, `/cost`, `/memory`,
`/model`, `/new`, and `!echo hi` (the raw-bash escape).

## 7. Memory survives reboot

⚠️ On a live ISO the filesystem is a RAM overlay — everything is erased at
power-off, by decision (PHASE2_PLAN.md D3). The live ISO **will** re-ask the
wizard every boot; that is expected, not a bug. Run this section on an
**installed** system: `./test.sh --installed`.

- [ ] Teach it something machine-specific ("the fan on this box runs loud above
      60°C").
- [ ] Exit cleanly with `/quit` — the shutdown distils facts; a hard reset skips it.
- [ ] The exit line reports facts remembered.
- [ ] Reboot.
- [ ] `/memory` lists the fact.
- [ ] Asking about it in a new session recalls it **without** being re-told.
- [ ] `~/.newton-os/memory.db` still exists and has grown.

## 8. Network-loss behaviour

No internet means no brain. It has to fail like a tool, not like a crash.

- [ ] With the machine online, start a conversation.
- [ ] Kill the network — on tty2: `sudo nmcli networking off`.
- [ ] Send a message. You get a **clear message**, not a traceback and not a
      silent hang.
- [ ] The error names the cause (unreachable API) and points at the recovery
      shell on tty2.
- [ ] The REPL stays alive at its prompt.
- [ ] `!ls` still works — local commands must not need the API.
- [ ] Restore the network (`sudo nmcli networking on`) and send another message:
      it recovers without a restart.
- [ ] Nothing was written to memory that claims a failed action succeeded.

## 9. Quitting newton lands in a shell, not a fresh agent

- [ ] On tty1, `/quit` (or Ctrl-D) drops to a plain bash prompt — **not** a new
      wifi/provider wizard and not immediately back in newton.
- [ ] `newton` at that prompt re-enters the agent with the same config.
- [ ] `exit` at that prompt logs out; tty1 then shows a fresh autologin.

## 10. tty2 recovery shell

Non-negotiable: the AI layer must never be the only way into the machine.

- [ ] `Ctrl-Alt-F2` gives a login prompt while newton is running on tty1.
- [ ] You can log in as `root` (no password) or `ai` (no password).
- [ ] It is a **plain bash shell** — not newton.
- [ ] Standard tools work: `nmcli`, `systemctl`, `journalctl`, `lspci`.
- [ ] `Ctrl-Alt-F1` returns to newton with the conversation intact.
- [ ] Killing newton on tty1 (`pkill -f newton` from tty2) still leaves tty2
      usable — the recovery path does not depend on the daemon.

---

## Real hardware pass

The VM proves the software; only hardware proves the distro. Repeat §§1–10 on a
physical machine, plus:

- [ ] Boots from USB in UEFI mode.
- [ ] Boots from USB in legacy BIOS mode, if the machine offers it.
- [ ] Real wifi hardware connects through §2 — including a wrong password.
- [ ] The adapt sequence finds and fixes at least one genuine gap (missing
      firmware, a driver quirk). This is milestone M3.
- [ ] Suspend/resume, if the machine supports it: does wifi come back?

## Recording a run

Note the ISO filename, the build date, the host, and any step that failed.
A checklist with no failures and no notes usually means it was not really run.

**Baseline timings** (fill in from a real run, so future slowness is legible as
a regression rather than just "emulation being emulation"):

| Step | Expected | Measured |
| --- | --- | --- |
| `./build.sh` from a warm pacman cache | ~10 min (437 packages + 268 MB venv, 1.5 GB ISO) | |
| Boot to newton prompt under `./test.sh` | not yet measured | |

If a build takes dramatically longer than the baseline, suspect a stalled mirror
rather than emulation — check the log for `Operation too slow` before waiting it out.
