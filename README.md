# PiToresk

PiToresk is a small, local web UI for the [Pi coding agent](https://github.com/earendil-works/pi). It runs on macOS and Linux, uses only the Python 3 standard library, and talks to Pi on your machine.

Formerly named PiBot; renamed to avoid confusion with the unrelated pibotspace/PiBot project.

- [Features](#features)
- [Use PiToresk from scripts and AI agents (CLI)](#use-pitoresk-from-scripts-and-ai-agents-cli)
- [Prerequisites](#prerequisites)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Security](#security)
- [ToDos](#todos)
- [Tests](#tests)
- [License](#license)

## Features

- **CLI for scripts and AI agents:** drive PiToresk from the terminal or from cloud agents such as Grok Bot. Sensitive work stays with the local model; the agent only reads the final result. See [docs/CLI.md](docs/CLI.md).
- **Projects:** add a local folder, switch between projects, rename them, or remove them from the list without deleting files.
- **Threads:** create, open, rename, resume, and delete Pi sessions per project. The chat shows streaming activity, a large response area, context usage, and a compaction badge. A finished job marks its thread unread until you open it.
- **Remember & Compact:** ask Pi to update the project's `AGENTS.md`, then compact long tool output in the thread file.
- **Scheduled routines:** daily or weekly jobs per project, with pause/resume, **Run now**, and delete confirmation. Routines are **read-only by default**. Enable **Allow writes** only when a routine must change files.
- **ToDos:** **+ ToDo** asks Pi to summarize the open chat into a title and task, stored per project. You can rename, delete, or **Run now**. A run uses its own thread, is read-only unless **Allow writes** is on, and is queued if Pi is busy. A failed run leaves the ToDo open.
- **Controls:** manual Stop (jobs are not given an automatic timeout), a write-permission toggle, an optional completion chime, and **Restart PiToresk** (disabled while Pi is running).
- **Quote, Copy, and Explain:** select text in a message to show **Quote**, **Copy**, and **Explain**. Quote inserts the selection into the prompt with `> ` on each line. Explain adds the same quote plus `Please explain this.` and sends only when **Choice sends** is on. Copy uses the clipboard, with a fallback for plain HTTP.
- **Folder picker:** **Choose folder…** next to the project path opens an in-page browser, including over Tailscale. **New folder** creates one subdirectory and opens it.
- **Choices:** when Pi needs a decision, it can end with a `choices` block. The last finished answer shows those options as buttons. **Choice sends** in the chat header controls whether a click only fills the prompt or also sends it.
- **Enter keys:** **⏎ sends** and **⇧⏎ sends** sit next to the prompt. Both are off by default, so Enter inserts a newline and Cmd/Ctrl+Enter sends.
- **Images:** pictures over 1,000,000 pixels are downscaled on a temporary copy before Pi sees them (`sips` on macOS). If `sips` is missing or fails, the original is used. Before an image job, PiToresk asks the provider whether the model accepts images and, if it does, adds `image` to that model in `~/.pi/agent/models.json`.
- **Errors:** if the last assistant message of a run reports an error, the chat shows it, including after you reopen the thread, and the job counts as failed.
- **Mobile-friendly layout** with independent scrolling on small screens.

## Use PiToresk from scripts and AI agents (CLI)

`pibot-cli.py` talks to a running PiToresk over its HTTP API, so a script or a cloud agent can start a local job and read only the final answer. PiToresk must already be running.

```sh
./pibot-cli.py status
./pibot-cli.py job "Review the open notes" --project Notes --new --wait
./pibot-cli.py result <thread>
```

The CLI keeps the name `pibot-cli` for compatibility. For another machine, including Tailscale, set `PIBOT_URL` (for example `http://100.64.0.12:8760`). Full command list, exit codes, and the checklist for agents: [docs/CLI.md](docs/CLI.md), including [Using PiToresk from Grok Bot or other AI agents](docs/CLI.md#using-pitoresk-from-grok-bot-or-other-ai-agents).

## Prerequisites

- Python 3.9 or newer
- The Pi coding agent CLI (`pi`) on your `PATH`
- A model Pi can already use, or an optional model/provider in PiToresk's config

PiToresk does not install Pi, start model servers, or require a specific local runtime. Configure Pi itself, or point PiToresk at a model Pi already knows. Optional OpenAI-compatible local endpoints such as Ollama, LM Studio, oMLX, or Strata work if Pi is configured to use them.

## Quick start

```sh
git clone <this-repository>
cd PiToresk
./check.sh
python3 server.py
```

`./check.sh` verifies Python, the Pi CLI, Pi's configured providers, and whether those model endpoints are reachable. If Pi's default model is down, the check suggests a reachable alternative and can write `config.json` for you. It never prints API keys, and it asks before overwriting an existing `config.json`. When every check passed, it offers to start PiToresk in the foreground. Use `--start` to start without asking, or `--no-start` to skip that offer.

Open [http://127.0.0.1:8760/](http://127.0.0.1:8760/). Add a project with **+ Project**, then create a thread or send a prompt. If a run fails, PiToresk shows the error text and a hint in the chat.

Useful flags:

```sh
python3 server.py --host 127.0.0.1 --port 8760 --config config.json
python3 server.py --open
```

`restart.sh` restarts the server. The UI button **Restart PiToresk** calls that script and reloads the page when the server is back.

Scripts and other agents can drive the same server with `pibot-cli.py`. See [docs/CLI.md](docs/CLI.md).

## Configuration

Copy `config.example.json` to `config.json`. CLI flags override the file.

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address |
| `port` | `8760` | HTTP port |
| `tailscale` | `false` | Also bind the local Tailscale IPv4 address when one is found |
| `pi_bin` | empty | Path to `pi`. Empty means auto-detect `pi` on `PATH` |
| `data_dir` | `data` | Sessions, project list, thread titles, and routines |
| `default_project_dir` | empty | Optional folder added as the first project on startup |
| `model` | empty | Optional Pi model ID. Empty uses Pi's own configured model |
| `provider` | empty | Optional Pi provider, used with `model` |
| `openai_base_url` | empty | Optional OpenAI-compatible base URL exported to the Pi process |
| `openai_api_key` | empty | Optional API key exported to the Pi process |

Leave `model` empty unless you want PiToresk to pass `--model` / `--provider` to Pi.

If prompts fail with a connection error, Pi is probably using a default provider whose local server is not running. Run `./check.sh`, start the missing server, or set `model` and `provider` to a reachable endpoint.

## Security

PiToresk is a local control panel for an agent that can read your files and, when writes are allowed, change them and run commands.

- The server binds to `127.0.0.1` by default. Do not expose it on a public interface.
- POST endpoints check `Host`, `Origin`, and `Content-Type` to reduce cross-site request risk.
- For remote use, prefer an SSH tunnel (`ssh -L 8760:127.0.0.1:8760 user@host`) or Tailscale with `"tailscale": true`. Treat Tailscale access as trusted-device access, not as a public website.
- Interactive jobs start in read-only mode until you enable **Allow writes**.
- Routines are read-only unless you explicitly enable **Allow writes** on that routine. Unattended write access can change or delete files in the project while you are away. Enable it only for routines you trust.
- `config.json` may contain an API key. It is gitignored; do not commit it.

Runtime files live under `data/` by default and are gitignored.

## ToDos

Open a project and a thread, then click **+ ToDo**. Pi reads that chat and stores a title plus a self-contained task in `data/todos.json`. The list shows only the selected project. **Run now** starts the ToDo in a new thread and restores the previous session afterwards. If Pi is busy, the ToDo is queued and the list shows **queued** instead of **Run now**. Writes stay off unless **Allow writes** is checked at the moment you click **Run now** or **Plan**.

**Plan** schedules one automatic run at a local date and time. The due time is consumed when that run starts, so a failure, stop, or restart does not retry it. A successful manual run also prevents the automatic run. A failed automatic run stays open, stores the error on the ToDo, and marks the new thread unread.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
