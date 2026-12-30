# PiToresk CLI

`pibot-cli.py` lets scripts and other agents drive a running PiToresk over its HTTP API. The command keeps the name `pibot-cli` for compatibility. It uses only the Python standard library. The server and the web UI stay unchanged.

```sh
python3 pibot-cli.py status
python3 pibot-cli.py job "Review the project" --project ~/projects/notes --new --wait
```

The base URL comes from `PIBOT_URL`. If that variable is empty, the CLI uses `http://127.0.0.1:<port>`, where `<port>` is the `port` in `config.json` next to the script, or `8760`. Set `PIBOT_URL` when PiToresk listens on another machine, for example over Tailscale:

```sh
export PIBOT_URL=http://100.64.0.12:8760
```

POST requests send `Origin` equal to that base URL, matching PiToresk's origin check. The `Host` header is the host and port of the URL.

| Command | Purpose |
|---|---|
| `status` | Model, whether Pi is busy, queue length, active project and thread |
| `projects` | List projects |
| `project-add <path> [--name N] [--create]` | Add a project. `--create` creates a missing folder |
| `threads [--project P] [--limit N]` | List newest threads (default 30, 0 = all) |
| `thread-new [--project P] [--title T]` | Create and open a thread |
| `thread-open <id>` | Open a thread in PiToresk and mark it read, same as the UI |
| `thread-rename <id> <title>` | Rename a thread |
| `job "<text>" [options]` | Send a prompt. Without `--wait`, print the thread id |
| `result <thread> [--full]` | Read the last answer and status of a thread |
| `stop` | Stop the running job |
| `todos [--project P]` | List ToDos |
| `todo-new "<text>" [--project P] [--title T] [--time YYYY-MM-DDTHH:MM] [--write]` | Create a ToDo, optionally scheduled |
| `routines [--project P]` | List routines |
| `routine-new "<text>" --time HH:MM [--day mon] [--name N] [--project P] [--write] [--inactive]` | Create a daily routine, or a weekly one with `--day` |

## Jobs

- `--project` accepts a path, name, or key. Without it, the active project is used. A project other than the open thread starts a new thread.
- `--thread <id>` continues a thread. `--new` starts a new one.
- `--image <file>` attaches an image (PNG, JPEG, GIF, WebP; up to four).
- Jobs are read-only unless `--write` is set, matching the web UI.
- `--thinking on|off` changes the global PiToresk thinking setting. The change stays saved and applies to later jobs from the UI as well. `on` uses `low` when thinking is currently off or unset.
- `--wait` waits up to 600 seconds (`--timeout S` changes that) and prints only status, thread, duration, and the last answer. Answers longer than about 2000 characters are truncated unless `--full` is set. A timeout does not stop the job.
- `result` reads the current job or the thread history through the API. It does not switch the open thread and does not mark the thread read.

## Output and exit codes

`--json` works before or after any command. See `python3 pibot-cli.py <command> --help`.

- `0`: success
- `1`: error
- `2`: timeout while waiting
- `3`: PiToresk is busy. `job ... --queue` enqueues the job instead.

## Using PiToresk from Grok Bot or other AI agents

A cloud agent can hand sensitive or local work to Pi on the machine that holds the files: bookkeeping, mailboxes, and project folders. Pi runs locally. The cloud agent only reads the final result and uses it to decide the next step.

Recommended thread titles: `<AgentName>: <topic>`, for example `Grok Bot: March invoices`.

Checklist:

1. Check `status` before sending work.
2. Run one job at a time. If PiToresk is busy, wait or stop; do not start a second job unless you mean to queue it.
3. Write a clear prompt with limits: which folder, what Pi may change, and what the answer should contain.
4. Read only the final answer (`job --wait` or `result`). Do not scrape intermediate tool output unless you are debugging.
5. If Pi fails, report the error. Do not take over the local task yourself.

`--thinking` changes the global setting, not just the current job.
