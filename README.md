# Newton OS

A command-line Linux distro where the primary interface is a chat REPL. See
[ABSTRACT_PLAN.md](ABSTRACT_PLAN.md) for the full build plan.

**Status: phases 1 and 3 done; phase 2 (the ISO) is next.** The agent has the
v1 tool set, remembers this machine between sessions, and runs either as a REPL
or a full-screen TUI. Every action passes the deterministic classifier and the
confirmation gate first, and lands in the audit log either way. Still to do:
the phase 1 exit test (a full week of real work through it only) and the
archiso profile.

## Interface

```sh
newton            # REPL
newton --tui      # full-screen: status bar, chat, machine panel (ctrl+t)
newton --no-memory
```

| | |
| --- | --- |
| `/help` | commands |
| `/new` | clear the conversation (distils it into memory first) |
| `/model <id> [provider]` | switch model, saved to config.yaml |
| `/memory` | what this machine has taught the AI — `/memory forget <id>` |
| `/cost` | tokens and spend, this session and all time |
| `/config`, `/audit` | current setup; recent commands including blocked ones |
| `!<cmd>` | run a command yourself — the AI sees it and its output |

`!` is the escape hatch for when the AI is in the way: no safety gate (you
typed it), still audited, and the output is fed back into the conversation so
the AI and you are looking at the same terminal.

## Memory

`~/.newton-os/memory.db` holds session transcripts and distilled facts. At the end
of a session one extra model call turns it into things worth keeping — durable
facts, and a **fault journal** pairing a symptom with whatever actually fixed
it. Facts go into the system prompt every session; a question whose wording
matches a past fault pulls that case in before the AI starts guessing.

```
› /memory
    1 fact   The hostname of this machine is BrainXs-MacBook-Pro-6.local.
    2 fact   The user prefers ripgrep over grep.
```

Cost is an estimate from LiteLLM's price table. Gateway model ids are usually
absent from it, so the vendor's own id underneath is used as a fallback — for
OpenRouter that means list price, not necessarily what you were charged.

## Tools

| Tool | Does | Risk |
| --- | --- | --- |
| `run_command(cmd, reason)` | Runs a shell command, returns stdout/stderr/exit code | classified per command |
| `read_file(path)` | File contents, capped at 100K chars | safe |
| `write_file(path, content, reason)` | Writes a file, backing the original up first | modifying, or confirm on system paths |
| `get_system_info()` | Distro, kernel, CPU, memory, disks, network, package manager | safe |
| `search_logs(query, since)` | journalctl, or dmesg / `log show` | safe |

Which of them exist on a given machine is the manifest's call, not the code's.

## Safety

- The classifier is a curated prefix/regex list in [safety.py](daemon/safety.py).
  It never calls the model — the layer that guards the AI cannot depend on it.
- **safe** (reads) run silently in dim text; **modifying** shows the command and
  the AI's reason; **destructive** prints in red and waits for a typed `y`.
- Manifest denylist entries are blocked outright, with no prompt and no
  override, and are matched on token boundaries — `rm -rf /` is about the root,
  not about `rm -rf /home/me/build`.
- Interpreters and build tools (`python`, `make`, `npm`, `pip`…) are never
  classified as reads; they run arbitrary code.
- Every dispatch is audited — executed, blocked, or declined — with the exit
  code and the conversation id.
- A blocked action is returned to the model as a tool result, so it explains
  itself and offers an alternative instead of retrying blind.

## Install

```sh
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

## Run

```sh
newton            # first run walks through provider / model / API key
newton --setup    # re-run the wizard
newton --config ./config.yaml
```

Commands inside the REPL: `/help`, `/new`, `/config`, `/audit`, `/quit`.

## Layout

```
daemon/
├── main.py             wiring + the REPL loop
├── repl.py             slash commands and the ! hatch (shared with the TUI)
├── config.py           config.yaml + first-run wizard
├── providers.py        LiteLLM wrapper, tool-call streaming, usage/cost
├── agent.py            agent loop + session memory
├── safety.py           command classifier + confirmation gate
├── memory.py           SQLite sessions, facts, fault journal
├── audit.py            append-only log of every action
├── ui.py               rich rendering
├── tui.py              Textual rendering — same UI interface
└── tools/
    ├── registry.py     manifest loader, schemas, dispatch
    ├── system.py       the v1 tool set
    └── manifests/
        └── laptop.yaml
iso/                    archiso profile                         [phase 2]
tests/
```

`ui.py` and `tui.py` are the only modules that render anything. The agent and
the gate talk to whichever one is loaded and cannot tell them apart, which is
what made the Textual front end additive rather than a rewrite.

## Config

`~/.config/newton-os/config.yaml` (override the directory with `NEWTON_CONFIG_DIR`):

```yaml
provider: openrouter         # openrouter | anthropic | openai | gemini
model: anthropic/claude-sonnet-5
api_key_env: OPENROUTER_API_KEY
confirm_destructive: true
manifest: laptop
max_tokens: 4096
```

`max_tokens` caps a single reply. Leaving it unset is not free: LiteLLM then
asks for the model's ceiling (65k+), and gateways like OpenRouter price the
worst case up front — on a small balance every request fails with a 402 before
a single token is generated.

`provider` decides the route, `model` is passed through to LiteLLM beneath it.
OpenRouter's model ids are themselves `<vendor>/<model>`, so the pair above
resolves to `openrouter/anthropic/claude-sonnet-5` — the same `model` string
under `provider: anthropic` would go straight to Anthropic instead. Slugs are
listed at [openrouter.ai/models](https://openrouter.ai/models).

The API key itself is never stored in this file. It is read from the environment
variable named by `api_key_env`; if that variable is unset, the wizard offers to
write it to `~/.newton-os/credentials.env` (mode 600), which the daemon loads at
startup. An exported variable always wins over the stored one.

Machine state lives under `~/.newton-os/` (override with `NEWTON_STATE_DIR`):
`audit.log`, `credentials.env`, and later `backups/`, `memory.db`,
`hardware.yaml`.

## Test

```sh
pytest
```
