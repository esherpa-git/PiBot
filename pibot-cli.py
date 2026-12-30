#!/usr/bin/env python3
"""Command-line client for a running PiToresk server. Python standard library only."""
from __future__ import annotations

import argparse
import base64
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ANSWER_LIMIT = 2000


class Fail(Exception):
    def __init__(self, message, code=1):
        Exception.__init__(self, message)
        self.code = code


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(1, "%s: error: %s\n" % (self.prog, message))


def configured_port():
    path = ROOT / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        port = int(data.get("port"))
        if 1 <= port <= 65535:
            return port
    except Exception:
        pass
    return 8760


def base_url():
    raw = (os.environ.get("PIBOT_URL") or "").strip().rstrip("/")
    if raw:
        return raw
    return "http://127.0.0.1:%s" % configured_port()


def api(path, data=None):
    base = base_url()
    headers = {"Accept": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers.update({"Content-Type": "application/json", "Origin": base})
    request = urllib.request.Request(base + path, data=body, headers=headers)
    try:
        with OPENER.open(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            message = payload.get("error") or str(exc)
        except Exception:
            message = str(exc)
        busy = exc.code == 409 and any(token in message.lower() for token in ("working", "busy", "queued"))
        raise Fail(message, 3 if busy else 1)
    except (urllib.error.URLError, OSError) as exc:
        raise Fail("PiToresk is not reachable (%s)." % exc)


def state():
    return api("/api/state")


def pi_state():
    return state().get("pi") or {}


def short(text, limit=90):
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def norm(path):
    return os.path.realpath(os.path.abspath(os.path.expanduser(path)))


def busy(snapshot):
    return bool((snapshot.get("pi") or {}).get("running"))


def require_idle(snapshot):
    if busy(snapshot):
        raise Fail("PiToresk is busy.", 3)


def project(snapshot, value=None):
    folders = [item for item in snapshot.get("folders", []) if not item.get("removed")]
    if value is None:
        session = snapshot.get("session") or {}
        key = session.get("folder")
        for item in folders:
            if item.get("key") == key:
                return item
        if len(folders) == 1:
            return folders[0]
        raise Fail("No project given and no active project found.")
    for item in folders:
        if value == item.get("key"):
            return item
    matches = [item for item in folders if str(item.get("label", "")).casefold() == value.casefold()]
    if len(matches) == 1:
        return matches[0]
    paths = [item for item in folders if norm(item.get("path", "")) == norm(value)]
    if paths:
        return paths[0]
    if len(matches) > 1:
        raise Fail("Project name %r is not unique; use the path or key." % value)
    raise Fail("Unknown project: %s" % value)


def find_thread(thread_id):
    for item in api("/api/pi/threads").get("threads", []):
        if item.get("id") == thread_id:
            return item
    raise Fail("Unknown thread: %s" % thread_id)


def history_result(thread_id):
    """Read the last answer through the API without opening the thread."""
    data = api("/api/pi/thread/history", {"id": thread_id})
    answer = ""
    status = "empty"
    start = None
    end = None
    for item in data.get("items") or []:
        role = item.get("role")
        stamp = item.get("ts")
        if role == "user":
            answer = ""
            status = "error"
            start = stamp or start
            end = stamp or end
        elif role == "assistant":
            text = str(item.get("text") or "").strip()
            if text:
                answer = text
            end = stamp or end
            status = "done"
        elif role == "error":
            text = str(item.get("text") or "").strip()
            if text:
                answer = (answer + "\n\n" if answer else "") + text
            end = stamp or end
            status = "error"
    duration = None
    if isinstance(start, (int, float)) and isinstance(end, (int, float)) and end >= start:
        duration = round(end - start, 1)
    return {"status": status, "thread": thread_id, "duration": duration, "answer": answer}


def job_result(job, text):
    if job.get("running"):
        status = "running"
    elif job.get("result") == "ok":
        status = "done"
    else:
        status = "error"
    start, end = job.get("started"), job.get("finished")
    duration = round((end or time.time()) - start, 1) if start else None
    answer = (text or "").strip()
    if status == "error":
        message = job.get("message") or "The Pi job failed."
        if message not in answer:
            answer = (answer + "\n\n" if answer else "") + message
    return {"status": status, "thread": job.get("session"), "duration": duration, "answer": answer}


def format_result(result, full=False):
    result = dict(result)
    text = result.get("answer") or ""
    if not full and len(text) > ANSWER_LIMIT:
        result["answer"] = text[:ANSWER_LIMIT] + "\n[… truncated, %d characters total; use --full]" % len(text)
        result["truncated"] = True
    else:
        result["truncated"] = False
    lines = [
        "status: %s" % result["status"],
        "thread: %s" % (result.get("thread") or "-"),
        "duration: %s" % ("%s s" % result["duration"] if result.get("duration") is not None else "-"),
    ]
    if result["answer"]:
        lines += ["", result["answer"]]
    code = 2 if result["status"] == "timeout" else (1 if result["status"] == "error" else 0)
    return result, "\n".join(lines), code


def wait_job(response, prompt, folder, timeout, full):
    deadline = time.monotonic() + timeout
    job_id = response.get("job_id")
    thread_id = response.get("session")
    queue_id = response.get("qid")
    started = time.time()
    captured = False
    while True:
        try:
            snapshot = pi_state()
        except Fail:
            if time.monotonic() >= deadline:
                return format_result({"status": "timeout", "thread": thread_id,
                                      "duration": round(time.time() - started, 1), "answer": ""}, full)
            time.sleep(1)
            continue
        job = snapshot.get("job") or {}
        if queue_id is not None and job_id is None:
            failure = [item for item in snapshot.get("queue_failures", []) if item.get("qid") == queue_id]
            if failure:
                raise Fail(failure[0].get("text") or "The queued job failed.")
            queued = any(item.get("qid") == queue_id for item in snapshot.get("queue", []))
            if (not queued and job.get("folder") == folder and job.get("prompt") == prompt[:2000]
                    and (job.get("started") or 0) >= started - 2):
                job_id, thread_id = job.get("id"), job.get("session")
        matches = job_id is not None and job.get("id") == job_id and (
            thread_id is None or job.get("session") == thread_id)
        if matches and job.get("started") and job["started"] < started - 120 and response.get("started"):
            matches = False
        if matches:
            if not job.get("running"):
                return format_result(job_result(job, snapshot.get("text")), full)
            captured = True
        elif captured or (job_id is not None and thread_id and job and job.get("id") != job_id):
            try:
                return format_result(history_result(thread_id), full)
            except Fail:
                pass
        elif job_id is not None and thread_id and not job:
            try:
                return format_result(history_result(thread_id), full)
            except Fail:
                pass
        if time.monotonic() >= deadline:
            return format_result({"status": "timeout", "thread": thread_id,
                                  "duration": round(time.time() - started, 1), "answer": ""}, full)
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))


def cmd_status(args):
    snapshot = state()
    pi = snapshot.get("pi") or {}
    session = pi.get("session") or {}
    result = {
        "model": pi.get("model_label") or pi.get("model") or "",
        "pi": "busy" if busy(snapshot) else "ready",
        "queue": len(pi.get("queue") or []),
        "project": session.get("folder_label") or session.get("folder"),
        "thread": session.get("id"),
        "thinking": pi.get("thinking") or "",
        "url": base_url(),
    }
    text = "%s | Pi %s | queue %d | project %s | thread %s" % (
        result["model"] or "-", result["pi"], result["queue"], result["project"] or "-", result["thread"] or "-")
    return result, text, 0


def cmd_projects(args):
    rows = [{"key": item.get("key"), "name": item.get("label"), "path": item.get("path")}
            for item in pi_state().get("folders", []) if not item.get("removed")]
    return rows, "\n".join("%s\t%s\t%s" % (row["key"], row["name"], row["path"]) for row in rows), 0


def abs_path(value):
    return os.path.abspath(os.path.expanduser(value))


def cmd_project_add(args):
    body = {"path": abs_path(args.path), "must_exist": not args.create}
    if args.name:
        body["title"] = args.name
    data = api("/api/pi/folder/add", body)
    return data, "%s (%s)" % (data.get("message") or "Project added.", data.get("key")), 0


def cmd_threads(args):
    rows = api("/api/pi/threads").get("threads", [])
    if args.project:
        key = project(pi_state(), args.project)["key"]
        rows = [item for item in rows if item.get("folder") == key]
    if args.limit > 0:
        rows = rows[: args.limit]
    rows = [{"id": item.get("id"), "title": item.get("title"), "project": item.get("folder_label"),
             "turns": item.get("turns")} for item in rows]
    return rows, "\n".join("%s\t%s\t%s" % (item["id"], item["project"], short(item["title"])) for item in rows), 0


def cmd_thread_new(args):
    snapshot = state()
    require_idle(snapshot)
    folder = project(snapshot.get("pi") or {}, args.project)
    data = api("/api/pi/new", {"title": args.title or "New thread", "folder": folder["key"]})
    return data, data.get("id") or "Thread created.", 0


def cmd_thread_open(args):
    data = api("/api/pi/thread/open", {"id": args.id})
    result = {"id": data.get("id"), "title": data.get("title"), "project": data.get("folder_label")}
    return result, "%s\t%s\t%s" % (result["id"], result["project"], short(result["title"])), 0


def cmd_thread_rename(args):
    api("/api/pi/thread/rename", {"id": args.id, "title": args.title})
    return {"ok": True, "id": args.id, "title": args.title}, "Thread renamed.", 0


def read_images(paths):
    mimes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp"}
    images = []
    for value in paths or []:
        path = Path(abs_path(value))
        mime = mimes.get(path.suffix.lower())
        if not mime:
            raise Fail("Unsupported image type: %s (PNG, JPEG, GIF, WebP)." % value)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise Fail("Image could not be read: %s" % exc)
        images.append({"data": base64.b64encode(data).decode("ascii"), "mimeType": mime})
    return images


def cmd_job(args):
    prompt = sys.stdin.read().strip() if args.text == "-" else args.text.strip()
    if not prompt:
        raise Fail("The prompt is empty.")
    images = read_images(args.image)
    snapshot = state()
    pi = snapshot.get("pi") or {}
    is_busy = busy(snapshot)
    if is_busy and not args.queue:
        raise Fail("PiToresk is busy. Use --queue to enqueue the job.", 3)
    session = pi.get("session") or {}
    thread = None
    if args.thread:
        thread = find_thread(args.thread)
        if args.project and project(pi, args.project)["key"] != thread.get("folder"):
            raise Fail("The thread belongs to another project.")
        folder = project(pi, thread.get("folder"))
    else:
        folder = project(pi, args.project)
    new = bool(args.new)
    if not thread and not new and session and session.get("folder") != folder["key"]:
        new = True
    if is_busy:
        if args.thinking:
            raise Fail("--thinking cannot be changed while a queued job is waiting and Pi is busy.", 3)
        if args.thread and session.get("id") != args.thread:
            raise Fail("The requested thread is not open and cannot be opened while Pi is working.", 3)
    else:
        if args.thread and session.get("id") != args.thread:
            api("/api/pi/thread/open", {"id": args.thread})
        if args.thinking:
            api("/api/pi/thinking", {"level": args.thinking})
    body = {"prompt": prompt, "folder": folder["key"], "write": bool(args.write), "new": new}
    if images:
        body["images"] = images
    data = api("/api/pi", body)
    if data.get("queued") and not args.queue:
        raise Fail("PiToresk became busy; the server queued the job (%s)." % data.get("qid"), 3)
    if args.wait or args.timeout is not None:
        return wait_job(data, prompt, folder["key"], args.timeout if args.timeout is not None else 600, args.full)
    if data.get("queued"):
        return ({"status": "queued", "queue": data.get("qid"), "position": data.get("position")},
                "queued\tposition %s" % data.get("position"), 0)
    result = {"status": "started", "thread": data.get("session")}
    return result, "started\tthread: %s" % data.get("session"), 0


def cmd_result(args):
    pi = pi_state()
    job = pi.get("job") or {}
    if job.get("session") == args.thread:
        result = job_result(job, pi.get("text"))
        if result["status"] == "running":
            result["answer"] = ""
        elif result["status"] == "done" and not result["answer"]:
            try:
                result["answer"] = history_result(args.thread)["answer"]
            except Fail:
                pass
    else:
        result = history_result(args.thread)
    return format_result(result, args.full)


def cmd_stop(args):
    data = api("/api/pi/stop", {})
    return data, "Pi stopped." if data.get("stopped") else "No job was running.", 0


def cmd_todos(args):
    pi = pi_state()
    rows = pi.get("todos") or []
    if args.project:
        key = project(pi, args.project)["key"]
        rows = [item for item in rows if item.get("folder") == key]
    out = [{"key": item.get("key"), "project": item.get("folder"), "status": item.get("status"),
            "title": item.get("title") or short(item.get("text")), "due": item.get("due"),
            "write": bool(item.get("allow_write")), "error": item.get("last_error")} for item in rows]
    lines = []
    for item in out:
        parts = [item["key"], str(item["project"]), str(item["status"])]
        if item["due"]:
            parts.append(item["due"] + (" write" if item["write"] else " read-only"))
        parts.append(short(item["title"]))
        if item["error"]:
            parts.append("error: " + short(item["error"]))
        lines.append("\t".join(parts))
    return out, "\n".join(lines), 0


def cmd_todo_new(args):
    pi = pi_state()
    folder = project(pi, args.project)
    due = None
    if args.time:
        try:
            when = datetime.datetime.strptime(args.time.replace(" ", "T"), "%Y-%m-%dT%H:%M")
        except ValueError:
            raise Fail("Use YYYY-MM-DDTHH:MM for --time.")
        if when.timestamp() <= time.time():
            raise Fail("The time is in the past.")
        due = when.strftime("%Y-%m-%dT%H:%M")
    if args.write and not due:
        raise Fail("--write applies only together with --time.")
    body = {"action": "add", "text": args.text, "folder": folder["key"]}
    if args.title:
        body["title"] = args.title
    data = api("/api/pi/todos", body)
    todo = data.get("todo") or {}
    key = todo.get("key")
    try:
        if due:
            todo = api("/api/pi/todos", {"action": "plan", "key": key, "due": due,
                                        "allow_write": bool(args.write)}).get("todo") or todo
    except Fail as exc:
        raise Fail("ToDo %s was created but could not be fully set up: %s" % (key, exc), exc.code)
    return todo, "ToDo %s created%s." % (key, " for " + due if due else ""), 0


def cmd_routines(args):
    pi = pi_state()
    rows = pi.get("routines") or []
    if args.project:
        key = project(pi, args.project)["key"]
        rows = [item for item in rows if item.get("folder") == key]
    out = []
    for item in rows:
        schedule = item.get("schedule")
        when = ("daily " if schedule == "daily" else
                "weekly %s " % (DAYS[item.get("weekday", 0)] if isinstance(item.get("weekday", 0), int)
                                and 0 <= item.get("weekday", 0) <= 6 else "?"))
        out.append({"key": item.get("key"), "name": item.get("label"), "project": item.get("folder"),
                    "schedule": when + str(item.get("time") or ""), "active": bool(item.get("active")),
                    "write": bool(item.get("allow_write")), "last_status": item.get("last_status") or ""})
    lines = ["\t".join([item["key"], item["name"], str(item["project"]), item["schedule"],
                        "active" if item["active"] else "inactive",
                        "write" if item["write"] else "read-only", str(item["last_status"])]).rstrip()
             for item in out]
    return out, "\n".join(lines), 0


def cmd_routine_new(args):
    pi = pi_state()
    folder = project(pi, args.project)
    routine = {
        "label": args.name or short(args.text, 60),
        "prompt": args.text,
        "schedule": "weekly" if args.day else "daily",
        "time": args.time,
        "weekday": DAYS.index(args.day) if args.day else 0,
        "folder": folder["key"],
        "active": not args.inactive,
        "allow_write": bool(args.write),
    }
    data = api("/api/pi/routines", {"action": "save", "routine": routine})
    routine = data.get("routine") or {}
    return routine, "Routine %s created." % routine.get("key"), 0


def positive(value):
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Please enter a number.")
    if number <= 0:
        raise argparse.ArgumentTypeError("Please enter a number greater than 0.")
    return number


def build_parser():
    common = Parser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON")
    parser = Parser(description="Control a running PiToresk over its HTTP API.", parents=[common])
    sub = parser.add_subparsers(dest="cmd", parser_class=Parser)
    sub.required = True

    def add(name, fn, help_text):
        item = sub.add_parser(name, help=help_text, description=help_text, parents=[common])
        item.set_defaults(fn=fn)
        return item

    def project_flag(item):
        item.add_argument("--project", metavar="PROJECT", help="Project path, name, or key (default: active project)")

    add("status", cmd_status, "Show model, Pi status, and the active thread")
    add("projects", cmd_projects, "List projects")
    item = add("project-add", cmd_project_add, "Add a project folder")
    item.add_argument("path")
    item.add_argument("--name", help="Project title")
    item.add_argument("--create", action="store_true", help="Create the folder if it is missing")

    item = add("threads", cmd_threads, "List threads")
    project_flag(item)
    item.add_argument("--limit", type=int, default=30, help="How many threads to show (default 30, 0 = all)")
    item = add("thread-new", cmd_thread_new, "Create and open a thread")
    project_flag(item)
    item.add_argument("--title", help="Thread title")
    item = add("thread-open", cmd_thread_open, "Open a thread in PiToresk and mark it read")
    item.add_argument("id")
    item = add("thread-rename", cmd_thread_rename, "Rename a thread")
    item.add_argument("id")
    item.add_argument("title")

    item = add("job", cmd_job, "Send a prompt to Pi")
    item.add_argument("text", help='Prompt text; "-" reads stdin')
    project_flag(item)
    group = item.add_mutually_exclusive_group()
    group.add_argument("--thread", metavar="ID", help="Continue an existing thread")
    group.add_argument("--new", action="store_true", help="Start a new thread")
    item.add_argument("--thinking", choices=["on", "off"], help="Change the global PiToresk thinking setting")
    item.add_argument("--image", action="append", metavar="FILE", help="Attach an image (up to 4 times)")
    item.add_argument("--write", action="store_true", help="Allow Pi to change files (default: read only)")
    item.add_argument("--wait", action="store_true", help="Wait for the job and print only the final answer")
    item.add_argument("--timeout", type=positive, metavar="S", help="Wait limit in seconds (implies --wait; default 600)")
    item.add_argument("--full", action="store_true", help="Print the whole answer")
    item.add_argument("--queue", action="store_true", help="Queue the job if Pi is busy")

    item = add("result", cmd_result, "Show the last answer of a thread")
    item.add_argument("thread")
    item.add_argument("--full", action="store_true", help="Print the whole answer")
    add("stop", cmd_stop, "Stop the running Pi job")

    item = add("todos", cmd_todos, "List ToDos")
    project_flag(item)
    item = add("todo-new", cmd_todo_new, "Create a ToDo")
    item.add_argument("text")
    project_flag(item)
    item.add_argument("--title", help="Short title")
    item.add_argument("--time", help="Run automatically at YYYY-MM-DDTHH:MM")
    item.add_argument("--write", action="store_true", help="A scheduled ToDo may write (default: read only)")

    item = add("routines", cmd_routines, "List routines")
    project_flag(item)
    item = add("routine-new", cmd_routine_new, "Create a routine")
    item.add_argument("text", help="Prompt text")
    project_flag(item)
    item.add_argument("--name", help="Routine name")
    item.add_argument("--time", required=True, help="Time HH:MM")
    item.add_argument("--day", choices=DAYS, help="Weekday for a weekly routine (omit for daily)")
    item.add_argument("--write", action="store_true", help="Routine may write (default: read only)")
    item.add_argument("--inactive", action="store_true", help="Create the routine paused")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = getattr(args, "json", False)
    try:
        data, text, code = args.fn(args)
    except Fail as exc:
        if as_json:
            print(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False))
        else:
            print("Error: %s" % exc, file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 130
    if as_json:
        print(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    elif text:
        print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
