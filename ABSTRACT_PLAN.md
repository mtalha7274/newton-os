# Newton OS — MVP Build Plan

**Goal:** A bootable, command-line-only Linux distro where the primary interface is a chat REPL. The user types plain English; the AI (via Claude / OpenAI / Gemini API key) runs system commands, adapts the OS to the hardware on first boot, diagnoses problems, and remembers this machine's history.

**Out of scope for MVP:** GUI, voice, local models (Ollama), driver writing, proactive monitoring, robot/drone tools. The architecture leaves sockets for all of these.

---

## Architecture

```
┌──────────────────────────────────────────┐
│ ai-shell (REPL, replaces login shell)    │
│  - chat loop, streaming output           │
│  - !cmd escape hatch to raw bash         │
├──────────────────────────────────────────┤
│ ai-daemon (agent core)                   │
│  - agent loop (LLM ⇄ tool calls)         │
│  - provider layer (LiteLLM)              │
│  - tool manifest loader                  │
│  - confirmation gate + audit log         │
│  - machine memory (SQLite)               │
├──────────────────────────────────────────┤
│ tools layer (subprocess to OS)           │
│  nmcli · pacman/apt · systemctl · dmesg  │
│  journalctl · lspci/lsusb · smartctl     │
├──────────────────────────────────────────┤
│ Stock Linux (Arch minimal / Debian)      │
└──────────────────────────────────────────┘
```

Key principle: **the daemon is hardware-agnostic; the tool manifest defines what this machine can do.** On a laptop it loads system tools. Later, on a Pi attached to a drone, it loads MAVLink tools. Same daemon everywhere. This is the "OS is a driver for the AI" thesis in code.

**Language:** Python 3.12. Fastest iteration for a hobby project, best library support (litellm, rich, pydantic). Rewrite hot paths in Rust later if ever needed.

---



## Phase 0 — Project setup (one evening)

1. Create repo `newton-os` with structure:

```
newton-os/
├── daemon/
│   ├── main.py          # entry point, REPL
│   ├── agent.py         # agent loop
│   ├── providers.py     # LiteLLM wrapper, provider config
│   ├── tools/
│   │   ├── registry.py  # manifest loader, tool dispatch
│   │   ├── system.py    # run_command, read/write_file, sysinfo
│   │   └── manifests/
│   │       └── laptop.yaml
│   ├── safety.py        # confirmation gate, command classifier
│   ├── memory.py        # SQLite session + fact store
│   └── audit.py         # append-only log of every command
├── iso/                 # Phase 2: archiso profile
├── tests/
└── pyproject.toml
```

1. Dependencies: `litellm`, `rich` (TUI rendering), `pydantic` (tool schemas), `pyyaml`.
2. Config file at `~/.config/newton-os/config.yaml`:

```yaml
provider: anthropic          # anthropic | openai | gemini
model: claude-sonnet-4-6
api_key_env: ANTHROPIC_API_KEY
confirm_destructive: true
manifest: laptop
```

First-run wizard: if no config exists, the REPL asks which provider, which key, writes the file. Support all three providers from day one; LiteLLM makes this one string change (`anthropic/...`, `openai/...`, `gemini/...`).

---



## Phase 1 — The agent (2 weekends)

Build and daily-drive the REPL on your existing machine before touching ISOs.

### 1.1 Tool set (v1)


| Tool                        | Does                                                    | Risk class |
| --------------------------- | ------------------------------------------------------- | ---------- |
| `run_command(cmd, reason)`  | Executes shell command, returns stdout/stderr/exit code | classified |
| `read_file(path)`           | Returns file content (size-capped)                      | safe       |
| `write_file(path, content)` | Writes file, backs up original to `~/.newton-os/backups/`   | confirm    |
| `get_system_info()`         | One-shot snapshot: CPU, RAM, disks, network, distro     | safe       |
| `search_logs(query, since)` | journalctl/dmesg grep helper                            | safe       |


Define each as a Pydantic model; the registry converts them to the provider's tool-call schema automatically.

### 1.2 Tool manifest format

```yaml
# manifests/laptop.yaml
machine_class: laptop
tools: [run_command, read_file, write_file, get_system_info, search_logs]
context: |
  This machine is a standard x86 Linux laptop. Package manager: {pkg}.
  Network: NetworkManager (nmcli). Init: systemd.
denylist:
  - "rm -rf /"
  - "dd if="
  - "mkfs"
  - ":(){ :|:& };:"
```

The manifest's `context` block is injected into the system prompt, so the AI always knows what kind of machine it is on and which package manager to use.

### 1.3 Agent loop

Standard tool-use loop: send conversation + tool schemas → if the model returns tool calls, execute through the safety gate → append results → repeat until the model returns text → stream text to the user. Cap at 15 tool iterations per user message to prevent runaways.

### 1.4 Safety gate (build this before giving it run_command)

Classify every command before execution:

- **safe** (read-only: ls, cat, lspci, systemctl status, journalctl…): run silently, show in dim text.
- **modifying** (package install, systemctl enable, writing config): show command + AI's `reason`, run, show result.
- **destructive** (rm, dd, mkfs, userdel, chown -R /, partition tools, anything with sudo on the denylist): print the exact command in red, require typed `y`.

Classification: a curated regex/prefix list, not the LLM (the safety layer must not depend on the thing it is guarding). Everything executed goes to `~/.newton-os/audit.log` with timestamp, command, exit code, and which conversation triggered it.

### 1.5 REPL polish

- Streaming responses (feels alive, matters a lot).
- `!<cmd>` runs raw bash, output also fed into conversation context so the AI sees what you did.
- `/new` clears conversation, `/model` switches provider, `/audit` shows recent actions.
- Keep all rendering behind a thin interface (e.g. a `UI` class with `show_user/show_ai/show_action/confirm`), so the Phase 3 Textual TUI replaces this file only.

**Phase 1 exit test:** on your daily machine, do a full week of real tasks through it only: install a package, fix a systemd unit, diagnose "why is X slow", write a cron/timer. If you keep reaching for bash instead, fix why.

---



## Phase 2 — Make it a distro (2–3 weekends)



### 2.1 Base choice

**Arch + archiso.** Best tooling for custom ISOs, minimal base, rolling kernel (newest hardware support). Debian live-build is the fallback if Arch feels too sharp.

### 2.2 ISO build

1. Start from the `releng` archiso profile.
2. Add packages: python, networkmanager, your daemon (installed as a package or copied into the airootfs), smartmontools, pciutils, usbutils.
3. Create user `ai`, auto-login on tty1 via a systemd override, with `ai-shell` as the login shell. tty2 keeps a normal bash login as the recovery hatch.
4. Bake the first-run wizard: first boot asks for wifi (via a minimal scripted nmcli flow, since the AI needs internet before it has a brain — this is the one flow that cannot depend on the API) and then the provider + API key.



### 2.3 First-boot adaptation flow

After connectivity + key, the daemon runs the **adapt sequence** automatically:

1. Collect: `lspci -k`, `lsusb`, `dmidecode`, `dmesg` errors, missing-firmware warnings.
2. Send snapshot to the LLM with the task: "produce a hardware manifest and a fix plan."
3. Write `~/.newton-os/hardware.yaml` (model, CPU, GPU, wifi chip, quirks found).
4. Execute the fix plan through the normal safety gate (firmware installs are `modifying` class).
5. Report conversationally: what works, what was fixed, what is unsupported.

`hardware.yaml` is loaded into context every session afterward, so the AI permanently "knows the ship."

**Phase 2 exit test:** boot the ISO in a VM and on one real machine (an old ThinkPad is the ideal target), reach a working wifi-connected chat prompt without touching bash.

---



## Phase 3 — Machine memory + polish (ongoing)

1. **SQLite memory** (`~/.newton-os/memory.db`): sessions table (transcripts), facts table (distilled: "user prefers X", "wifi chip needs reload after suspend", "fixed fan issue on 2026-08-30 by …"). After each session, one extra LLM call distills new facts. Facts are injected into the system prompt. This is what turns a chatbot into *this machine's* AI.
2. **Fault journal:** every diagnosis + outcome recorded; on similar symptoms the AI recalls the past case first.
3. **Error resilience:** API unreachable → clear message + drop to bash hint (this is the known cost of skipping the local model; revisit Ollama after MVP).
4. **Cost control:** show token usage per session; trim old conversation turns; keep `get_system_info` outputs summarized rather than raw-dumped.
5. **Full-screen TUI (Textual):** upgrade the rich REPL to a Textual app: status bar (machine · model · token cost · health dot), toggleable machine panel (live CPU/RAM/disk/wifi/temp + last actions from the audit log), chat pane, input bar. Design rule: no decoration, the sci-fi feel comes from showing real telemetry and real commands. Keep the REPL/UI strictly separated from the agent so this swap touches no daemon code.

---



## Safety rules (non-negotiable, from day one)

1. Deterministic classifier decides what needs confirmation, never the LLM.
2. Destructive ops always display the exact command and wait for typed confirmation.
3. Append-only audit log of every executed command.
4. `write_file` always backs up the original.
5. tty2 recovery shell always available; the AI layer must never be the only way into the machine.
6. Daemon runs as the `ai` user; sudo is invoked per-command through the gate, never a root daemon.

---



## Milestones


| #   | Milestone     | Definition of done                                                                                 | Est.         |
| --- | ------------- | -------------------------------------------------------------------------------------------------- | ------------ |
| M1  | Agent REPL    | Daily-drivable on your machine, all 3 providers work                                               | 2 weekends   |
| M2  | Bootable ISO  | VM boots to chat prompt, wizard works                                                              | 1–2 weekends |
| M3  | Real hardware | Old laptop: first-boot adapt sequence fixes at least one real gap (e.g. wifi firmware)             | 1 weekend    |
| M4  | Memory        | AI recalls a past fix in a new session                                                             | 1 weekend    |
| M5  | Demo          | A non-Linux friend installs it and completes: connect wifi, install an app, get one real diagnosis | —            |


Roughly 6–8 hobby weekends to M5. M1 alone is already a useful daily tool, which is what keeps side projects alive.

## Risks

- **API dependency:** no internet = no brain. Mitigated by scripted wifi setup + tty2; properly solved later by the Ollama tier.
- **Hallucinated commands:** mitigated by safety gate + audit log; also keep temperature low and the system prompt strict ("prefer standard tools, never guess device names, verify before acting").
- **Scope creep toward drone/GUI:** the manifest architecture is the pressure valve — new capability = new manifest, later, not now.



## First session checklist (tonight)

1. `mkdir newton-os && git init`, scaffold the tree above.
2. `pip install litellm rich pydantic pyyaml`.
3. Hardcode provider, write the agent loop with just `run_command` + `get_system_info` behind the gate.
4. Ask it: "what machine am I running on and is anything wrong in the logs?"

That first answer is the moment the project becomes real.