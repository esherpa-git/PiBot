#!/usr/bin/env python3
"""PiToresk: a local web UI for the Pi coding agent.

Python 3.9+ standard library only. Binds to 127.0.0.1 by default.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import pibot_check

ROOT = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8760
PI_READ_TOOLS = "read,grep,find,ls"
PI_WRITE_TOOLS = "read,grep,find,ls,bash,edit,write"
PI_MAX_OUTPUT = 200000
PI_MAX_PROMPT = 20000
PI_MAX_IMAGES = 4
PI_MAX_IMAGE_BYTES = 5 * 1024 * 1024
PI_MAX_IMAGE_TOTAL = 10 * 1024 * 1024
PI_MAX_REQUEST_BYTES = 20 * 1024 * 1024
PI_IMAGE_MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")
PI_IMAGE_PIXELS = 1000000
PI_IMAGE_CHECK_TTL = 180
PI_IMAGE_CHECK_CACHE = {}
PI_IMAGE_CHECK_LOCK = threading.RLock()
PI_CHOICE_PROMPT = (
    "Only when the user really must choose or decide, end your answer with a fenced code block "
    "like the example: 2 to 4 short options, one option per line, and no other text in the block. "
    "Otherwise do not add such a block.\n"
    "Example:\n"
    "```choices\n"
    "Yes, please do that\n"
    "No, leave it as is\n"
    "```"
)
FOLDER_TITLE_MAX = 60
THREAD_TITLE_MAX = 80
ROUTINE_LABEL_MAX = 80
ROUTINE_PROMPT_MAX = 4000
ROUTINE_GRACE = 300
THREAD_ID_RE = re.compile(r"^pibot-[0-9a-f]{16}$")
ROUTINE_KEY_RE = re.compile(r"^[0-9a-f]{16}$")
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
MD_LINK_RE = re.compile(r"^\[([^\[\]]*)\]\((.*)\)$", re.S)
SHRINK_MIN = 600
SHRINK_HEAD = 250
SHRINK_TAIL = 150
SHRINK_MARK = "[shrunk: "

REMEMBER_PROMPT = (
    "The user pressed Remember & Compact and approved this task. Do not ask for confirmation.\n\n"
    "Task: write the new and important information from this thread into AGENTS.md in THIS folder, "
    "that is the AGENTS.md in the current working directory. Do not edit the global ~/.pi/agent/AGENTS.md "
    "or any other file.\n"
    "- Revise this folder's AGENTS.md instead of only appending. Remove outdated or duplicate notes and keep it short.\n"
    "- If this folder's AGENTS.md already exists, back it up first in backups/ with the date and time.\n"
    "- Change only this file. Do not restart or stop anything.\n"
    "- If there is nothing new and important, say so and change nothing.\n"
    "Finish with two or three sentences describing what you wrote or changed, or that nothing new was found."
)

CONFIG = {}
DATA_DIR = ROOT / "data"
SESSION_DIR = DATA_DIR / "sessions"
PROJECTS_FILE = DATA_DIR / "projects.json"
TITLES_FILE = DATA_DIR / "thread-titles.json"
ROUTINES_FILE = DATA_DIR / "routines.json"
TODOS_FILE = DATA_DIR / "todos.json"
UNREAD_FILE = DATA_DIR / "unread.json"
THINKING_FILE = DATA_DIR / "thinking.json"
PI_AGENT_DIR = Path.home() / ".pi" / "agent"
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
THINKING_LOCK = threading.RLock()
PROJECTS_LOCK = threading.RLock()
TITLES_LOCK = threading.RLock()
ROUTINES_LOCK = threading.RLock()
TODOS_LOCK = threading.RLock()
UNREAD_LOCK = threading.RLock()
TODO_TEXT_MAX = 4000
TODO_TITLE_MAX = 60
TODO_CREATE_PROMPT = (
    "Create a ToDo for me. Summarize the ENTIRE conversation in this thread so that a Pi "
    "running this ToDo later, with no other context, knows everything important: the exact task, "
    "decisions and notes, constraints, file paths, names, and results that were mentioned. "
    "Reply in exactly this format, with no lines before or after:\n"
    "TITLE: <2 to 4 words saying what this is about>\n"
    "TEXT:\n"
    "<the ToDo text, addressed to the Pi that will run it, in full sentences or short bullets, "
    "at most 1500 characters>"
)
FILL_CACHE = {}
BOUND_HOSTS = set()
BOUND_PORT = DEFAULT_PORT
CONFIG_PATH = None
CLI_ARGS = None
PI = None
HUB = None


def now():
    return time.time()


def integer(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def log(message):
    print(message, flush=True)


def expand_path(raw):
    text = str(raw or "").strip()
    if text == "~" or text.startswith("~/"):
        return Path.home() / text[2:] if text != "~" else Path.home()
    return Path(text)


def tilde(path):
    home = str(Path.home())
    value = str(path)
    if value == home or value.startswith(home + os.sep):
        return "~" + value[len(home):]
    return value


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def default_config():
    return {
        "host": DEFAULT_HOST,
        "port": DEFAULT_PORT,
        "tailscale": False,
        "pi_bin": "",
        "data_dir": str(ROOT / "data"),
        "default_project_dir": "",
        "model": "",
        "provider": "",
        "openai_base_url": "",
        "openai_api_key": "",
        "folder_shortcut": "",
    }


def load_config(path=None, cli=None):
    """Load defaults, then optional config.json, then CLI overrides."""
    cfg = default_config()
    config_path = Path(path) if path else ROOT / "config.json"
    if config_path.is_file():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise SystemExit("Could not read config file %s: %s" % (config_path, exc))
        if not isinstance(data, dict):
            raise SystemExit("Config file %s must contain a JSON object." % config_path)
        for key in cfg:
            if key in data and data[key] is not None:
                cfg[key] = data[key]
    if cli is not None:
        if getattr(cli, "host", None):
            cfg["host"] = cli.host
        if getattr(cli, "port", None) is not None:
            cfg["port"] = cli.port
        if getattr(cli, "data_dir", None):
            cfg["data_dir"] = cli.data_dir
        if getattr(cli, "pi_bin", None):
            cfg["pi_bin"] = cli.pi_bin
    cfg["host"] = str(cfg.get("host") or DEFAULT_HOST).strip() or DEFAULT_HOST
    cfg["port"] = integer(cfg.get("port"), DEFAULT_PORT)
    if cfg["port"] <= 0 or cfg["port"] > 65535:
        raise SystemExit("Port must be between 1 and 65535.")
    cfg["tailscale"] = bool(cfg.get("tailscale"))
    cfg["pi_bin"] = str(cfg.get("pi_bin") or "").strip()
    cfg["data_dir"] = str(expand_path(cfg.get("data_dir") or (ROOT / "data")))
    cfg["default_project_dir"] = str(cfg.get("default_project_dir") or "").strip()
    cfg["model"] = str(cfg.get("model") or "").strip()
    cfg["provider"] = str(cfg.get("provider") or "").strip()
    cfg["openai_base_url"] = str(cfg.get("openai_base_url") or "").strip()
    cfg["openai_api_key"] = str(cfg.get("openai_api_key") or "").strip()
    cfg["folder_shortcut"] = str(cfg.get("folder_shortcut") or "").strip()
    return cfg


def apply_config(cfg):
    global CONFIG, DATA_DIR, SESSION_DIR, PROJECTS_FILE, TITLES_FILE, ROUTINES_FILE, TODOS_FILE, UNREAD_FILE, THINKING_FILE
    CONFIG = dict(cfg)
    DATA_DIR = Path(cfg["data_dir"])
    SESSION_DIR = DATA_DIR / "sessions"
    PROJECTS_FILE = DATA_DIR / "projects.json"
    TITLES_FILE = DATA_DIR / "thread-titles.json"
    ROUTINES_FILE = DATA_DIR / "routines.json"
    TODOS_FILE = DATA_DIR / "todos.json"
    UNREAD_FILE = DATA_DIR / "unread.json"
    THINKING_FILE = DATA_DIR / "thinking.json"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SESSION_DIR.mkdir(parents=True, exist_ok=True)


def pi_env():
    env = dict(os.environ)
    parts = [item for item in env.get("PATH", "").split(os.pathsep) if item]
    extras = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(Path.home() / ".npm-global" / "bin"),
    ]
    for extra in extras:
        if extra not in parts:
            parts.append(extra)
    env["PATH"] = os.pathsep.join(parts)
    if CONFIG.get("openai_base_url"):
        env["OPENAI_BASE_URL"] = CONFIG["openai_base_url"]
        env["OPENAI_API_BASE"] = CONFIG["openai_base_url"]
    if CONFIG.get("openai_api_key"):
        env["OPENAI_API_KEY"] = CONFIG["openai_api_key"]
    return env


def detect_pi_bin():
    configured = (CONFIG.get("pi_bin") or "").strip()
    if configured:
        path = expand_path(configured)
        return str(path) if path.exists() else configured
    found = shutil.which("pi", path=pi_env().get("PATH"))
    return found or "pi"


def selected_model():
    model = (CONFIG.get("model") or "").strip()
    provider = (CONFIG.get("provider") or "").strip()
    if model and provider and "/" not in model:
        return provider + "/" + model, provider + " / " + model
    if model:
        return model, model
    return "", "Pi default model"


def pi_available():
    binary = detect_pi_bin()
    if Path(binary).is_file() or shutil.which(binary, path=pi_env().get("PATH")):
        return True, binary
    return False, binary


def pi_command(session_id, write, rpc=False):
    found, binary = pi_available()
    if not found:
        raise FileNotFoundError("Pi was not found (%s). Install the Pi CLI or set pi_bin in config.json. Run ./check.sh." % binary)
    args = [
        binary, "--mode", "rpc" if rpc else "json",
        "--session-dir", str(SESSION_DIR),
        "--session-id", session_id,
        "--no-approve", "--no-mcp", "--no-extensions",
    ]
    model, _label = selected_model()
    provider = (CONFIG.get("provider") or "").strip()
    if provider and model and "/" not in (CONFIG.get("model") or ""):
        args += ["--provider", provider, "--model", CONFIG.get("model")]
    elif model:
        args += ["--model", model]
    if write:
        args += ["--tools", PI_WRITE_TOOLS, "--exclude-tools", "mcp__*,powershell,codemode"]
    else:
        args += ["--tools", PI_READ_TOOLS, "--exclude-tools", "mcp__*,bash,edit,write,powershell,codemode"]
    level = thinking_level()
    if level:
        args += ["--thinking", level]
    args += ["--append-system-prompt", PI_CHOICE_PROMPT]
    return args


def tailscale_ip():
    candidates = [
        shutil.which("tailscale"),
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/usr/local/bin/tailscale",
        "/opt/homebrew/bin/tailscale",
    ]
    for exe in candidates:
        if not exe or not Path(exe).exists():
            continue
        try:
            result = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=4)
            ip = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
            if result.returncode == 0 and re.fullmatch(r"100\.\d+\.\d+\.\d+", ip):
                return ip
        except Exception:
            continue
    try:
        result = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=4)
        text = result.stdout
    except Exception:
        text = ""
    if not text:
        try:
            result = subprocess.run(["ip", "-4", "addr"], capture_output=True, text=True, timeout=4)
            text = result.stdout
        except Exception:
            text = ""
    for ip in re.findall(r"inet (100\.\d+\.\d+\.\d+)", text):
        second = int(ip.split(".")[1])
        if 64 <= second <= 127:
            return ip
    return None


def host_ok(handler):
    """Allow a GET from this PiToresk host. Origin is checked only when the client sends one."""
    port = handler.server.server_address[1]
    hosts = set(BOUND_HOSTS) or {"127.0.0.1", "localhost"}
    hosts.update({"127.0.0.1", "localhost"})
    allowed_hosts = {host + ":" + str(port) for host in hosts}
    host = (handler.headers.get("Host") or "").strip().lower()
    if host not in allowed_hosts:
        return False
    origins = handler.headers.get_all("Origin") or []
    if len(origins) > 1:
        return False
    if origins and origins[0].strip().lower() not in {"http://" + item for item in allowed_hosts}:
        return False
    site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False
    return True


def origin_ok(handler):
    """Allow POST only from this PiToresk origin: JSON, matching Host, matching Origin."""
    ctype = (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return False
    port = handler.server.server_address[1]
    hosts = set(BOUND_HOSTS) or {"127.0.0.1", "localhost"}
    hosts.update({"127.0.0.1", "localhost"})
    allowed_hosts = {host + ":" + str(port) for host in hosts}
    host = (handler.headers.get("Host") or "").strip().lower()
    if host not in allowed_hosts:
        return False
    origins = handler.headers.get_all("Origin") or []
    if len(origins) > 1:
        return False
    if origins:
        origin = origins[0].strip().lower()
        if origin not in {"http://" + item for item in allowed_hosts}:
            return False
    site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return False
    if not origins and site != "same-origin":
        return False
    return True


def projects_check():
    try:
        text = PROJECTS_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except Exception as exc:
        return "projects.json could not be read (%s). The file was left unchanged." % exc
    try:
        data = json.loads(text)
    except Exception:
        return "projects.json is damaged (invalid JSON). The file was not overwritten."
    if not isinstance(data, dict) or not isinstance(data.get("folders"), list):
        return "projects.json is damaged (expected an object with a folders list). The file was not overwritten."
    return None


def load_projects():
    try:
        data = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except Exception:
        return []
    items = data.get("folders") if isinstance(data, dict) else None
    out = []
    for item in items or []:
        if isinstance(item, dict) and isinstance(item.get("key"), str) and isinstance(item.get("path"), str):
            out.append({
                "key": item["key"],
                "label": str(item.get("label") or item["path"]),
                "path": item["path"],
                "removed": bool(item.get("removed")),
            })
    return out


def save_projects(items):
    atomic_write(PROJECTS_FILE, json.dumps({"folders": items}, ensure_ascii=False, indent=1))


def project_key(path):
    return "proj-" + hashlib.sha1(os.path.realpath(str(path)).encode("utf-8")).hexdigest()[:12]


def all_projects():
    out = {}
    for item in load_projects():
        out[item["key"]] = (item["label"], Path(item["path"]))
    return out


def project_label(key, fallback="?"):
    for item in load_projects():
        if item["key"] == key:
            return item["label"] + (" (removed from the list)" if item["removed"] else "")
    return fallback


def project_list(session_folder=None):
    out = []
    for item in load_projects():
        if item["removed"] and item["key"] != session_folder:
            continue
        label = item["label"] + (" (removed from the list)" if item["removed"] else "")
        out.append({
            "key": item["key"],
            "label": label,
            "custom": not item["removed"],
            "path": tilde(item["path"]),
            "removed": item["removed"],
        })
    return out


def seed_default_project():
    raw = (CONFIG.get("default_project_dir") or "").strip()
    if not raw:
        return
    if projects_check() is not None:
        log("Default project was not added because projects.json is damaged.")
        return
    path = Path(os.path.realpath(str(expand_path(raw))))
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        log("Could not create default project directory %s: %s" % (path, exc))
        return
    with PROJECTS_LOCK:
        items = load_projects()
        real = str(path)
        for item in items:
            if os.path.realpath(item["path"]) == real:
                return
        items.append({
            "key": project_key(path),
            "label": path.name or tilde(path),
            "path": real,
            "removed": False,
        })
        save_projects(items)


def clean_title(data, field="title"):
    title = data.get(field) if isinstance(data, dict) else None
    if not isinstance(title, str) or not title.strip():
        return None, "Please enter a title."
    title = " ".join(title.split())
    if len(title) > FOLDER_TITLE_MAX:
        return None, "The title is too long (at most %s characters)." % FOLDER_TITLE_MAX
    if "[" in title or "]" in title:
        return None, "The title must not contain square brackets."
    return title, None


def thinking_level():
    """Return the saved thinking level, or an empty string when Pi's own default is used."""
    try:
        data = json.loads(THINKING_FILE.read_text(encoding="utf-8"))
    except Exception:
        return ""
    level = data.get("level") if isinstance(data, dict) else None
    return level if level in THINKING_LEVELS else ""


def thinking_api(data):
    if not isinstance(data, dict):
        return 400, {"error": "Invalid request"}
    raw = str(data.get("level") or "").strip().lower()
    if raw == "on":
        current = thinking_level()
        raw = current if current and current != "off" else "low"
    elif raw == "off":
        raw = "off"
    if raw not in THINKING_LEVELS:
        return 400, {"error": "Thinking must be on, off, or a Pi thinking level."}
    with THINKING_LOCK:
        try:
            atomic_write(THINKING_FILE, json.dumps({"level": raw}, ensure_ascii=False) + "\n")
            os.chmod(THINKING_FILE, 0o600)
        except Exception:
            return 500, {"error": "The thinking setting could not be saved."}
    return 200, {"ok": True, "level": raw}


def folder_browse(raw):
    """List subdirectories only. Defaults to the home folder and hides dot-folders."""
    raw = raw if raw else str(Path.home())
    if not isinstance(raw, str) or len(raw) > 1000 or "\x00" in raw:
        return 400, {"error": "Invalid path."}
    if raw == "~" or raw.startswith("~/"):
        raw = str(Path.home()) + raw[1:]
    if not raw.startswith("/"):
        return 400, {"error": "Please enter an absolute path or a path starting with ~."}
    current = os.path.abspath(os.path.normpath(raw))
    parent = os.path.dirname(current)
    result = {
        "path": current,
        "parent": parent if parent != current else None,
        "dirs": [],
        "home": str(Path.home()),
        "desktop": str(Path.home() / "Desktop"),
        "shortcut": (CONFIG.get("folder_shortcut") or "").strip(),
    }
    try:
        names = []
        with os.scandir(current) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        names.append(entry.name)
                except OSError:
                    continue
        names = [name for name in names if not any(0xD800 <= ord(char) <= 0xDFFF for char in name)]
        result["dirs"] = sorted(names, key=lambda name: (name.casefold(), name))
        return 200, result
    except PermissionError:
        result["error"] = "No permission to open this folder."
        return 403, result
    except FileNotFoundError:
        result["error"] = "This folder does not exist."
        return 404, result
    except NotADirectoryError:
        result["error"] = "This path is not a folder."
        return 400, result
    except OSError:
        result["error"] = "This folder could not be read."
        return 400, result


def folder_create(data):
    """Create exactly one new subdirectory inside an existing folder."""
    if not isinstance(data, dict):
        return 400, {"error": "Invalid request."}
    parent = data.get("path")
    name = data.get("name")
    if not isinstance(parent, str) or not parent.startswith("/") or len(parent) > 1000 or "\x00" in parent:
        return 400, {"error": "Invalid path."}
    if not isinstance(name, str):
        return 400, {"error": "Please enter a name for the new folder."}
    name = name.strip()
    if not name:
        return 400, {"error": "Please enter a name for the new folder."}
    if "/" in name or "\\" in name or any(ord(char) < 32 or ord(char) == 127 for char in name):
        return 400, {"error": "The folder name must not contain a slash or control characters."}
    if name in (".", ".."):
        return 400, {"error": "The folder name must not be . or ..."}
    try:
        too_long = len(name.encode("utf-8")) > 255
    except UnicodeError:
        return 400, {"error": "Invalid folder name."}
    parent = os.path.abspath(os.path.normpath(parent))
    target = os.path.join(parent, name)
    if too_long or len(target) > 1000:
        return 400, {"error": "The folder name or path is too long."}
    try:
        os.mkdir(target)
    except FileExistsError:
        return 409, {"error": "A file or folder with this name already exists."}
    except PermissionError:
        return 403, {"error": "No permission to create a folder here."}
    except FileNotFoundError:
        return 404, {"error": "The parent folder does not exist."}
    except NotADirectoryError:
        return 400, {"error": "The given path is not a folder."}
    except OSError:
        return 400, {"error": "The new folder could not be created."}
    return 200, {"ok": True, "path": target}


def folder_add(data):
    damaged = projects_check()
    if damaged:
        return 500, {"error": damaged}
    raw = data.get("path") if isinstance(data, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return 400, {"error": "Please enter a path."}
    raw = raw.strip()
    title = None
    must_exist = isinstance(data, dict) and data.get("must_exist") is True
    if isinstance(data, dict) and isinstance(data.get("title"), str) and data.get("title").strip() and not raw.startswith("["):
        title, err = clean_title(data)
        if err:
            return 400, {"error": err}
    if raw.startswith("["):
        match = MD_LINK_RE.match(raw)
        if not match:
            return 400, {"error": "The [Title](path) form is incomplete. Example: [Notes](~/Projects/notes)"}
        title = " ".join(match.group(1).split())
        raw = match.group(2).strip()
        if not title:
            return 400, {"error": "The title in square brackets is missing."}
        if len(title) > FOLDER_TITLE_MAX:
            return 400, {"error": "The title is too long (at most %s characters)." % FOLDER_TITLE_MAX}
        if not raw:
            return 400, {"error": "The path in parentheses is missing."}
    raw = raw.strip('"').strip("'")
    if len(raw) > 1000 or "\x00" in raw:
        return 400, {"error": "Invalid path."}
    if raw == "~" or raw.startswith("~/") or raw.startswith("/"):
        path = expand_path(raw) if raw.startswith("~") else Path(raw)
    else:
        return 400, {"error": "Please enter an absolute path (starting with /) or a path starting with ~."}
    path = Path(os.path.normpath(str(path)))
    if path.exists() and not path.is_dir():
        return 400, {"error": "This path is a file, not a folder."}
    if must_exist and not path.is_dir():
        return 400, {"error": "This folder does not exist: " + str(path)}
    real = Path(os.path.realpath(str(path)))
    with PROJECTS_LOCK:
        items = load_projects()
        for item in items:
            if os.path.realpath(item["path"]) == str(real):
                changed = False
                if title and item["label"] != title:
                    item["label"] = title
                    changed = True
                if item["removed"]:
                    item["removed"] = False
                    changed = True
                    try:
                        save_projects(items)
                    except Exception:
                        return 500, {"error": "The project list could not be saved."}
                    return 200, {"ok": True, "key": item["key"], "created": False,
                                 "message": "The folder " + item["label"] + " is back in the list."}
                if changed:
                    try:
                        save_projects(items)
                    except Exception:
                        return 500, {"error": "The project list could not be saved."}
                    return 200, {"ok": True, "key": item["key"], "created": False,
                                 "message": "This folder was already in the list. The title is now: " + title + "."}
                return 200, {"ok": True, "key": item["key"], "created": False,
                             "message": "This folder is already in the list: " + item["label"] + "."}
        created = False
        if not real.is_dir():
            try:
                real.mkdir(parents=True, exist_ok=False)
                created = True
            except Exception as exc:
                return 500, {"error": "The folder could not be created: " + str(exc)}
        label = title or tilde(real)
        key = project_key(real)
        items.append({"key": key, "label": label, "path": str(real), "removed": False})
        try:
            save_projects(items)
        except Exception:
            return 500, {"error": "The project list could not be saved."}
    message = ("Folder created and added: " if created else "Folder added: ") + label + "."
    return 200, {"ok": True, "key": key, "created": created, "message": message}


def folder_rename(data):
    damaged = projects_check()
    if damaged:
        return 500, {"error": damaged}
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str):
        return 400, {"error": "Unknown project."}
    title, err = clean_title(data)
    if err:
        return 400, {"error": err}
    with PROJECTS_LOCK:
        items = load_projects()
        for item in items:
            if item["key"] == key and not item["removed"]:
                item["label"] = title
                try:
                    save_projects(items)
                except Exception:
                    return 500, {"error": "The project list could not be saved."}
                return 200, {"ok": True, "key": key, "message": "New title: " + title + "."}
    return 400, {"error": "Unknown project."}


def folder_delete(data):
    damaged = projects_check()
    if damaged:
        return 500, {"error": damaged}
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str):
        return 400, {"error": "Unknown project."}
    with PROJECTS_LOCK:
        items = load_projects()
        for item in items:
            if item["key"] == key and not item["removed"]:
                item["removed"] = True
                try:
                    save_projects(items)
                except Exception:
                    return 500, {"error": "The project list could not be saved."}
                return 200, {"ok": True, "message": "Removed from the list: " + item["label"] + ". Nothing was deleted on disk."}
    return 400, {"error": "Unknown project."}


def titles_load():
    try:
        data = json.loads(TITLES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def titles_save(titles):
    atomic_write(TITLES_FILE, json.dumps(titles, ensure_ascii=False, indent=1))


def routines_check():
    try:
        text = ROUTINES_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except Exception as exc:
        return "routines.json could not be read (%s). The file was left unchanged." % exc
    try:
        data = json.loads(text)
    except Exception:
        return "routines.json is damaged (invalid JSON). The file was not overwritten."
    if not isinstance(data, list):
        return "routines.json is damaged (expected a list). The file was not overwritten."
    return None


def load_routines():
    try:
        data = json.loads(ROUTINES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("key"), str)]


def save_routines(routines):
    atomic_write(ROUTINES_FILE, json.dumps(routines, ensure_ascii=False, indent=1))


def routine_update(key, **fields):
    if not key:
        return
    damaged = routines_check()
    if damaged:
        log("Routine update skipped: " + damaged)
        return
    with ROUTINES_LOCK:
        routines = load_routines()
        for item in routines:
            if item.get("key") == key:
                item.update(fields)
                break
        else:
            return
        try:
            save_routines(routines)
        except Exception as exc:
            log("Could not save routine status: " + repr(exc))


def routine_clean(data):
    if not isinstance(data, dict):
        return None, "Invalid request."
    label = " ".join(str(data.get("label") or "").split())
    if not label:
        return None, "Please enter a name."
    if len(label) > ROUTINE_LABEL_MAX:
        return None, "The name is too long (at most %s characters)." % ROUTINE_LABEL_MAX
    prompt = str(data.get("prompt") or "").strip()
    if not prompt:
        return None, "Please enter a prompt."
    if len(prompt) > ROUTINE_PROMPT_MAX:
        return None, "The prompt is too long (at most %s characters)." % ROUTINE_PROMPT_MAX
    schedule = data.get("schedule") or data.get("typ")
    if schedule in ("taeglich", "daily"):
        schedule = "daily"
    elif schedule in ("woechentlich", "weekly"):
        schedule = "weekly"
    else:
        return None, "Invalid schedule."
    match = TIME_RE.match(str(data.get("time") or data.get("zeit") or ""))
    if not match:
        return None, "Please enter a time in HH:MM format."
    weekday = 0
    if schedule == "weekly":
        try:
            weekday = int(data.get("weekday", data.get("tag", 0)))
        except Exception:
            weekday = -1
        if weekday < 0 or weekday > 6:
            return None, "Invalid weekday."
    folder = data.get("folder") or data.get("ordner")
    if not isinstance(folder, str) or folder not in all_projects():
        return None, "Unknown project."
    active = data.get("active", data.get("aktiv", True))
    if not isinstance(active, bool):
        return None, "Invalid status."
    allow_write = bool(data.get("allow_write", data.get("schreiben", False)))
    key = data.get("key")
    if not (isinstance(key, str) and ROUTINE_KEY_RE.match(key)):
        key = uuid.uuid4().hex[:16]
    return {
        "key": key,
        "label": label,
        "prompt": prompt,
        "schedule": schedule,
        "time": "{0:02d}:{1}".format(int(match.group(1)), match.group(2)),
        "weekday": weekday,
        "folder": folder,
        "active": active,
        "allow_write": allow_write,
    }, None


def routine_sched_ts(routine, when=None):
    """Unix timestamp of today's scheduled start, or None if it is not due today."""
    match = TIME_RE.match(str(routine.get("time") or ""))
    if not match:
        return None
    day = when or dt.datetime.now()
    if routine.get("schedule") == "weekly":
        try:
            if day.weekday() != int(routine.get("weekday", 0)):
                return None
        except Exception:
            return None
    return day.replace(hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0).timestamp()


def todos_check():
    try:
        text = TODOS_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except Exception as exc:
        return "todos.json could not be read (%s). The file was left unchanged." % exc
    try:
        data = json.loads(text)
    except Exception:
        return "todos.json is damaged (invalid JSON). The file was not overwritten."
    if not isinstance(data, list):
        return "todos.json is damaged (expected a list). The file was not overwritten."
    return None


def load_todos():
    try:
        data = json.loads(TODOS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and isinstance(item.get("key"), str)]


def save_todos(todos):
    """Atomic write with a unique temp file, mode 600. Caller holds TODOS_LOCK."""
    TODOS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=TODOS_FILE.name + ".", suffix=".tmp", dir=str(TODOS_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(todos, ensure_ascii=False, indent=1))
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, str(TODOS_FILE))
        os.chmod(TODOS_FILE, 0o600)
    except Exception:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        raise


def todo_split(raw):
    raw = str(raw or "").strip()
    title = ""
    match = re.search(r"(?im)^[ \t]*TITLE[ \t]*:[ \t]*(.+?)[ \t]*$", raw)
    if match:
        title = match.group(1).strip()
    text = raw
    match_text = re.search(r"(?im)^[ \t]*TEXT[ \t]*:[ \t]*(.*)$", raw)
    if match_text:
        text = raw[match_text.end():].strip()
    elif match:
        text = (raw[:match.start()] + raw[match.end():]).strip()
    if not title:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = short_text(first, TODO_TITLE_MAX).rstrip("…")
    return title[:TODO_TITLE_MAX].strip(), text


def todo_update(key, **fields):
    if not key:
        return
    with TODOS_LOCK:
        if todos_check() is not None:
            log("ToDo update skipped because todos.json is damaged.")
            return
        todos = load_todos()
        for item in todos:
            if item.get("key") == key:
                item.update(fields)
                break
        else:
            return
        try:
            save_todos(todos)
        except Exception as exc:
            log("Could not save ToDo status: " + repr(exc))


def find_todo(key):
    for item in load_todos():
        if item.get("key") == key:
            return item
    return None


DUE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})(?::(\d{2}))?$")


def todo_due_ts(todo):
    """Unix time of a ToDo due stamp in local server time, or None if invalid."""
    raw = str((todo or {}).get("due") or "").strip()
    match = DUE_RE.match(raw)
    if not match:
        return None
    stamp = match.group(1) + (":" + match.group(2) if match.group(2) else ":00")
    try:
        return dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S").timestamp()
    except Exception:
        return None


def todos_api(data):
    if not isinstance(data, dict):
        return 400, {"error": "Invalid request"}
    action = data.get("action")
    if action == "create":
        return PI.todo_create()
    if action == "run":
        write = data.get("write", False)
        if not isinstance(write, bool):
            return 400, {"error": "Invalid permissions"}
        with TODOS_LOCK:
            damaged = todos_check()
        if damaged:
            return 500, {"error": damaged}
        return PI.todo_run(data.get("key"), write)
    if action == "plan":
        return todo_plan(data)
    if action not in ("add", "rename", "delete"):
        return 400, {"error": "Unknown action."}
    with TODOS_LOCK:
        damaged = todos_check()
        if damaged:
            return 500, {"error": damaged}
        todos = load_todos()
        if action == "add":
            text = str(data.get("text") or "").strip()
            if not text:
                return 400, {"error": "The ToDo text is empty."}
            if len(text) > TODO_TEXT_MAX:
                return 400, {"error": "The ToDo text is too long (at most %s characters)." % TODO_TEXT_MAX}
            title = str(data.get("title") or "").strip()[:TODO_TITLE_MAX]
            folder = data.get("folder")
            if not isinstance(folder, str) or folder not in all_projects():
                return 400, {"error": "Unknown project."}
            thread = str(data.get("thread") or "").strip()[:80] or None
            todo = {
                "key": uuid.uuid4().hex[:16],
                "title": title or short_text(text, TODO_TITLE_MAX).rstrip("…"),
                "text": text,
                "folder": folder,
                "thread": thread,
                "created": now(),
                "status": "open",
                "completed": None,
            }
            todos.append(todo)
            try:
                save_todos(todos)
            except Exception:
                return 500, {"error": "The ToDo could not be saved."}
            return 200, {"ok": True, "todo": todo}
        key = data.get("key")
        target = None
        for item in todos:
            if item.get("key") == key:
                target = item
                break
        if target is None:
            return 404, {"error": "Unknown ToDo."}
        if action == "rename":
            title = str(data.get("title") or "").strip()
            if not title:
                return 400, {"error": "The title must not be empty."}
            if len(title) > TODO_TITLE_MAX:
                return 400, {"error": "The title is too long (at most %s characters)." % TODO_TITLE_MAX}
            target["title"] = title
            try:
                save_todos(todos)
            except Exception:
                return 500, {"error": "The title could not be saved."}
            return 200, {"ok": True, "todo": target}
        try:
            save_todos([item for item in todos if item.get("key") != key])
        except Exception:
            return 500, {"error": "The ToDo could not be deleted."}
        return 200, {"ok": True}


def todo_plan(data):
    """Set or clear a one-shot due time. Empty due removes the schedule."""
    key = data.get("key")
    with TODOS_LOCK:
        damaged = todos_check()
        if damaged:
            return 500, {"error": damaged}
        todos = load_todos()
        target = None
        for item in todos:
            if item.get("key") == key:
                target = item
                break
        if target is None:
            return 404, {"error": "Unknown ToDo."}
        if target.get("status") == "done":
            return 409, {"error": "This ToDo has already been run."}
        raw = data.get("due")
        if raw is None or not str(raw).strip():
            target.pop("due", None)
            target.pop("allow_write", None)
            target.pop("consumed", None)
        else:
            due = str(raw).strip()
            if not DUE_RE.match(due):
                return 400, {"error": "Invalid time. Use YYYY-MM-DDTHH:MM, with optional seconds."}
            ts = todo_due_ts({"due": due})
            if ts is None:
                return 400, {"error": "Invalid time. Use YYYY-MM-DDTHH:MM, with optional seconds."}
            if ts <= now():
                return 400, {"error": "The scheduled time is in the past."}
            if "allow_write" in data and not isinstance(data.get("allow_write"), bool):
                return 400, {"error": "allow_write must be true or false."}
            if "write" in data and "allow_write" not in data and not isinstance(data.get("write"), bool):
                return 400, {"error": "allow_write must be true or false."}
            target["due"] = due
            if "allow_write" in data:
                target["allow_write"] = data.get("allow_write")
            elif "write" in data:
                target["allow_write"] = data.get("write")
            else:
                target["allow_write"] = False
            target.pop("consumed", None)
            target.pop("last_error", None)
            target.pop("error_at", None)
        try:
            save_todos(todos)
        except Exception:
            return 500, {"error": "The scheduled time could not be saved."}
        return 200, {"ok": True, "todo": target}


def routines_api(data):
    if not isinstance(data, dict):
        return 400, {"error": "Invalid request"}
    action = data.get("action")
    damaged = routines_check()
    if damaged:
        return 500, {"error": damaged}
    with ROUTINES_LOCK:
        routines = load_routines()
        if action == "save":
            clean, err = routine_clean(data.get("routine"))
            if clean is None:
                return 400, {"error": err}
            for index, item in enumerate(routines):
                if item.get("key") == clean["key"]:
                    clean["last_run"] = item.get("last_run")
                    clean["last_status"] = item.get("last_status")
                    routines[index] = clean
                    break
            else:
                clean["last_run"] = None
                clean["last_status"] = ""
                routines.append(clean)
            try:
                save_routines(routines)
            except Exception:
                return 500, {"error": "The routine could not be saved."}
            return 200, {"ok": True, "routine": clean}
        key = data.get("key")
        target = None
        for item in routines:
            if item.get("key") == key:
                target = item
                break
        if target is None:
            return 404, {"error": "Unknown routine."}
        if action == "delete":
            try:
                save_routines([item for item in routines if item.get("key") != key])
            except Exception:
                return 500, {"error": "The routine could not be deleted."}
            return 200, {"ok": True}
        if action == "toggle":
            target["active"] = not bool(target.get("active"))
            try:
                save_routines(routines)
            except Exception:
                return 500, {"error": "The routine could not be updated."}
            return 200, {"ok": True, "routine": target}
    if action == "run":
        return PI.routine_run(key)
    return 400, {"error": "Unknown action."}


def thread_files():
    found = {}
    try:
        entries = list(SESSION_DIR.iterdir())
    except Exception:
        return found
    for path in entries:
        if path.suffix != ".jsonl" or path.is_symlink() or not path.is_file():
            continue
        stem = path.stem
        tid = stem.split("_", 1)[1] if "_" in stem else ""
        if THREAD_ID_RE.match(tid):
            found[tid] = path
    return found


def pi_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    return ""


def entry_ts(entry, message):
    stamp = message.get("timestamp") if isinstance(message, dict) else None
    if isinstance(stamp, (int, float)) and stamp > 0:
        return stamp / 1000.0 if stamp > 1e11 else float(stamp)
    stamp = entry.get("timestamp") if isinstance(entry, dict) else None
    if isinstance(stamp, str):
        try:
            return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except Exception:
            return None
    return None


def read_thread(path):
    info = {"cwd": None, "first": "", "items": [], "model": None, "turns": 0, "created": None}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return info
    tools = []
    for line in lines:
        try:
            entry = json.loads(line)
        except Exception:
            continue
        kind = entry.get("type")
        if kind == "session":
            info["cwd"] = entry.get("cwd")
            info["created"] = entry.get("timestamp")
        elif kind == "model_change":
            if entry.get("provider") and entry.get("modelId"):
                info["model"] = str(entry["provider"]) + "/" + str(entry["modelId"])
        elif kind == "message":
            message = entry.get("message") or {}
            role = message.get("role")
            if role == "user":
                if tools:
                    info["items"].append({"role": "tools", "text": ", ".join(tools[:12]) + (" …" if len(tools) > 12 else "")})
                    tools = []
                content = message.get("content")
                text = pi_text(content).strip()
                images = sum(1 for part in content if isinstance(part, dict) and part.get("type") == "image") if isinstance(content, list) else 0
                if images:
                    text = (text + " " if text else "") + ("1 image" if images == 1 else str(images) + " images")
                info["turns"] += 1
                if not info["first"]:
                    info["first"] = text
                info["items"].append({"role": "user", "text": text[:PI_MAX_OUTPUT], "ts": entry_ts(entry, message)})
            elif role == "assistant":
                content = message.get("content")
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") == "toolCall":
                            tools.append(str(part.get("name") or "tool"))
                text = pi_text(content).strip()
                error_text = assistant_error_text(message)
                if text or error_text:
                    if tools:
                        info["items"].append({"role": "tools", "text": ", ".join(tools[:12]) + (" …" if len(tools) > 12 else "")})
                        tools = []
                    if text:
                        info["items"].append({"role": "assistant", "text": text[:PI_MAX_OUTPUT], "ts": entry_ts(entry, message)})
                    if error_text:
                        info["items"].append({
                            "role": "error",
                            "text": pibot_check.format_run_error("Pi could not complete the request.", error_text),
                            "ts": entry_ts(entry, message),
                        })
    if tools:
        info["items"].append({"role": "tools", "text": ", ".join(tools[:12]) + (" …" if len(tools) > 12 else "")})
    return info


def folder_key_for_cwd(cwd):
    if not cwd:
        return None
    try:
        real = os.path.realpath(cwd)
    except Exception:
        return None
    for key, (_label, path) in all_projects().items():
        if os.path.realpath(str(path)) == real:
            return key
    return None


def short_text(text, limit=60):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def thread_compression(path):
    shrunk = 0
    try:
        backup_dir = path.parent / "_backups"
        if backup_dir.is_dir():
            shrunk = sum(1 for item in backup_dir.iterdir() if item.name.startswith(path.name + ".before-shrink-"))
    except Exception:
        shrunk = 0
    compacted = 0
    marker = False
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        marker = SHRINK_MARK in raw
        for line in raw.splitlines():
            if '"compaction"' not in line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if isinstance(entry, dict) and entry.get("type") == "compaction":
                compacted += 1
    except Exception:
        pass
    if shrunk == 0 and marker:
        shrunk = 1
    return {"shrunk_count": shrunk, "compaction_count": compacted, "compressed_count": shrunk + compacted}


def reserve_tokens():
    try:
        settings = json.loads((PI_AGENT_DIR / "settings.json").read_text(encoding="utf-8"))
        compaction = settings.get("compaction") if isinstance(settings, dict) else None
        reserve = compaction.get("reserveTokens") if isinstance(compaction, dict) else None
        if isinstance(reserve, (int, float)) and reserve >= 0:
            return int(reserve)
    except Exception:
        pass
    return 16384


def context_window(model):
    if not model or "/" not in str(model):
        return None
    provider, model_id = str(model).split("/", 1)
    try:
        data = json.loads((PI_AGENT_DIR / "models.json").read_text(encoding="utf-8"))
        block = (data.get("providers") or {}).get(provider) or {}
    except Exception:
        return None
    window = None
    for item in block.get("models") or []:
        if isinstance(item, dict) and item.get("id") == model_id and isinstance(item.get("contextWindow"), (int, float)):
            window = item["contextWindow"]
    override = (block.get("modelOverrides") or {}).get(model_id) if isinstance(block.get("modelOverrides"), dict) else None
    if isinstance(override, dict) and isinstance(override.get("contextWindow"), (int, float)):
        window = override["contextWindow"]
    return int(window) if isinstance(window, (int, float)) and window > 0 else None


def model_supports_image(model):
    if not model or "/" not in str(model):
        return None
    provider, model_id = str(model).split("/", 1)
    try:
        data = json.loads((PI_AGENT_DIR / "models.json").read_text(encoding="utf-8"))
        block = (data.get("providers") or {}).get(provider) or {}
    except Exception:
        return None
    inputs = None
    found = False
    for item in block.get("models") or []:
        if isinstance(item, dict) and item.get("id") == model_id:
            found = True
            if isinstance(item.get("input"), list):
                inputs = item["input"]
            break
    override = (block.get("modelOverrides") or {}).get(model_id) if isinstance(block.get("modelOverrides"), dict) else None
    if isinstance(override, dict) and isinstance(override.get("input"), list):
        found = True
        inputs = override["input"]
    if not found:
        return None
    if inputs is None:
        return False
    return "image" in inputs


def provider_models_url(base_url):
    base = (base_url or "").rstrip("/")
    if not base:
        return ""
    if base.endswith("/models"):
        return base
    if base.endswith("/v1"):
        return base + "/models"
    return base + "/v1/models"


def reported_image_support(entry):
    """True/False when the provider reports image support, else None."""
    def from_list(values):
        if not isinstance(values, list) or not values:
            return None
        vals = {str(value).strip().lower() for value in values if isinstance(value, str)}
        if vals & {"image", "images", "vision", "image_url", "input_image"}:
            return True
        if "text" in vals:
            return False
        return None

    if not isinstance(entry, dict):
        return None
    arch = entry.get("architecture")
    for values in (arch.get("input_modalities") if isinstance(arch, dict) else None, entry.get("input_modalities")):
        result = from_list(values)
        if result is not None:
            return result
    cap = entry.get("capabilities")
    if isinstance(cap, list):
        if any(isinstance(value, str) and value.lower() in ("vision", "image", "images") for value in cap):
            return True
    elif isinstance(cap, dict):
        for key in ("vision", "image", "images"):
            if cap.get(key) is True:
                return True
        result = from_list(cap.get("input_modalities"))
        if result is None:
            result = from_list(cap.get("input"))
        if result is not None:
            return result
    modalities = entry.get("modalities")
    if isinstance(modalities, dict):
        result = from_list(modalities.get("input", modalities.get("input_modalities")))
    elif isinstance(modalities, str):
        result = from_list([part.strip() for part in modalities.split("->", 1)[0].replace(",", "+").split("+")])
    else:
        result = from_list(modalities)
    if result is not None:
        return result
    if isinstance(cap, dict):
        for key in ("vision", "image", "images"):
            if cap.get(key) is False:
                return False
    return None


def add_image_to_models(provider, model_id):
    """Add image input for one model in models.json. Never removes capabilities."""
    tmp = None
    path = PI_AGENT_DIR / "models.json"
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        block = (data.get("providers") or {}).get(provider) or {}
        targets = []
        for item in block.get("models") or []:
            if isinstance(item, dict) and item.get("id") == model_id:
                targets.append(item)
                break
        overrides = block.get("modelOverrides")
        override = overrides.get(model_id) if isinstance(overrides, dict) else None
        if isinstance(override, dict) and isinstance(override.get("input"), list):
            targets.append(override)
        changed = False
        for target in targets:
            inputs = target.get("input")
            if not isinstance(inputs, list):
                inputs = ["text"]
            if "image" not in inputs:
                target["input"] = list(inputs) + ["image"]
                changed = True
        if not changed:
            return
        mode = path.stat().st_mode & 0o777
        backup = path.with_name("models.json.bak")
        if not backup.exists():
            fd = os.open(str(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
        fd, tmp = tempfile.mkstemp(prefix=".models.json.", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        os.chmod(tmp, mode or 0o600)
        if path.read_bytes() != raw:
            raise RuntimeError("models.json changed during the update")
        os.replace(tmp, str(path))
        tmp = None
        log("models.json: added image input for %s/%s." % (provider, model_id))
    except Exception as exc:
        log("models.json: could not add image input (%s)." % type(exc).__name__)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def live_image_support(model, refresh=False):
    """Ask the provider whether the model accepts images. None means no usable answer."""
    if not model or "/" not in str(model):
        return None
    provider, model_id = str(model).split("/", 1)
    try:
        data = json.loads((PI_AGENT_DIR / "models.json").read_text(encoding="utf-8"))
        block = (data.get("providers") or {}).get(provider) or {}
    except Exception:
        return None
    base = str(block.get("baseUrl") or block.get("base_url") or "").rstrip("/")
    url = provider_models_url(base)
    if not url:
        return None
    key = (provider, model_id)
    with PI_IMAGE_CHECK_LOCK:
        hit = PI_IMAGE_CHECK_CACHE.get(key)
        if hit is not None and not refresh and time.monotonic() - hit[0] < PI_IMAGE_CHECK_TTL:
            result = hit[1]
        else:
            result = None
            try:
                headers = {"Accept": "application/json"}
                request = Request(url, headers=headers)
                try:
                    response = urlopen(request, timeout=3)
                except HTTPError as exc:
                    if exc.code not in (401, 403):
                        raise
                    token = block.get("apiKey")
                    if not isinstance(token, str) or not token or token.startswith(("!", "$")):
                        raise
                    request = Request(url, headers={"Accept": "application/json", "Authorization": "Bearer " + token})
                    response = urlopen(request, timeout=3)
                with response:
                    payload = json.loads(response.read().decode("utf-8"))
                entries = payload.get("data", []) if isinstance(payload, dict) else []
                for entry in entries if isinstance(entries, list) else []:
                    if isinstance(entry, dict) and str(entry.get("id")) == model_id:
                        result = reported_image_support(entry)
                        break
            except Exception:
                result = None
            PI_IMAGE_CHECK_CACHE[key] = (time.monotonic(), result)
        if result is True:
            add_image_to_models(provider, model_id)
        return result


def refresh_image_support():
    """Probe the configured model after PiToresk starts. Failures are ignored."""
    model, _label = selected_model()
    if not model:
        return
    try:
        live_image_support(model, refresh=True)
    except Exception:
        pass


def sips_bin():
    found = shutil.which("sips")
    if found:
        return found
    fallback = Path("/usr/bin/sips")
    return str(fallback) if fallback.is_file() else ""


def resize_image(image):
    """Downscale a temporary copy when the image has more than 1,000,000 pixels."""
    binary = sips_bin()
    if not binary:
        log("Image was not resized because sips is not available; using the original.")
        return image
    try:
        formats = {
            "image/png": ("png", "png"),
            "image/jpeg": ("jpg", "jpeg"),
            "image/gif": ("gif", "gif"),
            "image/webp": ("webp", "webp"),
        }
        mime = image.get("mimeType")
        ext, fmt = formats[mime]
        with tempfile.TemporaryDirectory(prefix="pibot-image-") as tmp:
            src = Path(tmp) / ("input." + ext)

            def dimensions(path):
                result = subprocess.run(
                    [binary, "-g", "pixelWidth", "-g", "pixelHeight", str(path)],
                    capture_output=True, text=True, timeout=20, check=True,
                )
                width = re.search(r"pixelWidth:\s*(\d+)", result.stdout)
                height = re.search(r"pixelHeight:\s*(\d+)", result.stdout)
                if not width or not height or int(width.group(1)) <= 0 or int(height.group(1)) <= 0:
                    raise ValueError("image size unreadable")
                return int(width.group(1)), int(height.group(1))

            src.write_bytes(base64.b64decode(image["data"], validate=True))
            width, height = dimensions(src)
            if width * height <= PI_IMAGE_PIXELS:
                return image
            scale = (float(PI_IMAGE_PIXELS) / (width * height)) ** 0.5
            new_width = max(1, int(width * scale))
            new_height = max(1, int(height * scale))

            def convert(path, format_name):
                subprocess.run(
                    [binary, "--resampleHeightWidth", str(new_height), str(new_width),
                     "-s", "format", format_name, str(src), "--out", str(path)],
                    capture_output=True, text=True, timeout=30, check=True,
                )
                out_width, out_height = dimensions(path)
                if out_width * out_height > PI_IMAGE_PIXELS:
                    raise ValueError("image is still too large after resizing")
                data = path.read_bytes()
                if not data:
                    raise ValueError("empty resize result")
                return data

            out_mime = mime
            out = Path(tmp) / ("output." + ext)
            if mime == "image/webp":
                try:
                    data = convert(out, fmt)
                except Exception:
                    out_mime = "image/png"
                    data = convert(Path(tmp) / "output.png", "png")
            else:
                data = convert(out, fmt)
            result = dict(image)
            result.update(data=base64.b64encode(data).decode("ascii"), mimeType=out_mime)
            return result
    except Exception as exc:
        log("Image could not be resized; using the original (%s)." % type(exc).__name__)
        return image


def chars_content(content):
    if isinstance(content, str):
        return len(content)
    total = 0
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                total += len(str(part.get("text") or ""))
            elif part.get("type") == "image":
                total += 4800
    return total


def estimate_message(message):
    if not isinstance(message, dict):
        return 0
    role = message.get("role")
    chars = 0
    if role == "system":
        chars = chars_content(message.get("content"))
        if isinstance(message.get("sections"), dict):
            chars += sum(len(value) for value in message["sections"].values() if isinstance(value, str))
        if message.get("toolsAdded"):
            chars += len(json.dumps(message["toolsAdded"]))
    elif role == "assistant":
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    chars += len(str(part.get("text") or ""))
                elif part.get("type") == "thinking":
                    chars += len(str(part.get("thinking") or ""))
                elif part.get("type") == "toolCall":
                    chars += len(str(part.get("name") or "")) + len(json.dumps(part.get("arguments"), ensure_ascii=False, separators=(",", ":")))
                elif part.get("type") == "image":
                    chars += 4800
        elif isinstance(content, str):
            chars = len(content)
    elif role in ("user", "custom", "toolResult"):
        chars = chars_content(message.get("content"))
    elif role == "bashExecution":
        if message.get("excludeFromContext"):
            return 0
        chars = len(str(message.get("command") or "")) + len(str(message.get("output") or ""))
    elif role in ("branchSummary", "compactionSummary"):
        chars = len(str(message.get("summary") or ""))
    return -(-chars // 4)


def usage_tokens(message):
    if not isinstance(message, dict) or message.get("role") != "assistant" or message.get("stopReason") in ("aborted", "error"):
        return 0
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return 0
    try:
        total = usage.get("totalTokens") or (
            int(usage.get("input") or 0) + int(usage.get("output") or 0)
            + int(usage.get("cacheRead") or 0) + int(usage.get("cacheWrite") or 0)
        )
        return int(total) if total and total > 0 else 0
    except Exception:
        return 0


def entry_messages(entry):
    kind = entry.get("type")
    if kind == "message":
        message = entry.get("message")
        if not isinstance(message, dict):
            return []
        if message.get("role") == "system" and message.get("content") is None:
            message = dict(message, content="")
        return [message]
    if kind == "custom_message":
        return [{"role": "custom", "content": entry.get("content")}]
    if kind == "branch_summary" and entry.get("summary"):
        return [{"role": "branchSummary", "summary": entry.get("summary")}]
    if kind == "compaction":
        out = []
        if isinstance(entry.get("systemMessage"), dict):
            out.append(entry["systemMessage"])
        out.append({"role": "compactionSummary", "summary": entry.get("summary") or ""})
        return out
    return []


def thread_fill_compute(path):
    entries = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        raw = ""
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    model = None
    for entry in entries:
        if entry.get("type") == "model_change" and entry.get("provider") and entry.get("modelId"):
            model = str(entry["provider"]) + "/" + str(entry["modelId"])
    by_id = {entry.get("id"): entry for entry in entries if entry.get("id")}
    body = [entry for entry in entries if entry.get("type") != "session"]
    if body and all("parentId" in entry for entry in body) and len(by_id) == len([entry for entry in entries if entry.get("id")]):
        path_entries = []
        current = entries[-1] if entries else None
        seen = set()
        while isinstance(current, dict) and current.get("type") != "session" and id(current) not in seen:
            seen.add(id(current))
            path_entries.append(current)
            parent = current.get("parentId")
            current = by_id.get(parent) if parent else None
        path_entries.reverse()
    else:
        path_entries = body
    compact_idx = None
    for index, entry in enumerate(path_entries):
        if entry.get("type") == "compaction":
            compact_idx = index
    projected = []
    if compact_idx is None:
        for entry in path_entries:
            projected.append((entry, entry_messages(entry)))
    else:
        compact = path_entries[compact_idx]
        projected.append((compact, entry_messages(compact)))
        first_kept = compact.get("firstKeptEntryId")
        found = False
        for entry in path_entries[:compact_idx]:
            if entry.get("id") == first_kept:
                found = True
            message = entry.get("message") if entry.get("type") == "message" else None
            if found and not (isinstance(message, dict) and message.get("role") == "system"):
                projected.append((entry, entry_messages(entry)))
        for entry in path_entries[compact_idx + 1:]:
            if entry.get("type") == "compaction":
                continue
            projected.append((entry, entry_messages(entry)))
    messages = []
    owner = []
    for index, (_entry, items) in enumerate(projected):
        for message in items:
            messages.append(message)
            owner.append(index)
    last = None
    for index in range(len(messages) - 1, -1, -1):
        if usage_tokens(messages[index]):
            last = index
            break
    estimated = False
    if last is not None and compact_idx is not None:
        compact_proj = owner[0] if owner else None
        if owner[last] <= compact_proj and projected[owner[last]][0] is not path_entries[compact_idx]:
            last = None
        elif projected[owner[last]][0] is path_entries[compact_idx]:
            last = None
        else:
            pos = path_entries.index(projected[owner[last]][0]) if projected[owner[last]][0] in path_entries else -1
            if pos <= compact_idx:
                last = None
    if last is not None:
        tokens = usage_tokens(messages[last]) + sum(estimate_message(message) for message in messages[last + 1:])
        estimated = len(messages) > last + 1
    else:
        system = None
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "system":
                system = message
        tokens = estimate_message(system) if system else 0
        tokens += sum(estimate_message(message) for message in messages if not (isinstance(message, dict) and message.get("role") == "system"))
        estimated = tokens > 0
    window = context_window(model)
    limit = (window - reserve_tokens()) if window else None
    if limit is not None and limit <= 0:
        limit = None
    percent = int(round(100.0 * tokens / limit)) if limit else None
    return {"tokens": int(tokens), "limit": limit, "percent": percent, "estimated": bool(estimated),
            "model": model, "compacted": compact_idx is not None}


def shrink_text(text):
    keep = SHRINK_HEAD + SHRINK_TAIL
    cut = len(text) - keep
    return (text[:SHRINK_HEAD] + "\n… " + SHRINK_MARK + str(cut) + " characters removed] …\n"
            + text[len(text) - SHRINK_TAIL:]), cut


def shrink_thread(path):
    path = Path(path)
    try:
        raw = path.read_bytes()
    except Exception:
        return False, "The thread file could not be read.", {}
    before_fill = thread_fill(path) or {}
    lines = raw.decode("utf-8", "surrogateescape").split("\n")
    out = []
    changed = 0
    saved_chars = 0
    for line in lines:
        if not line.strip() or '"toolResult"' not in line:
            out.append(line)
            continue
        try:
            entry = json.loads(line)
        except Exception:
            out.append(line)
            continue
        message = entry.get("message") if isinstance(entry, dict) and entry.get("type") == "message" else None
        if not (isinstance(message, dict) and message.get("role") == "toolResult"):
            out.append(line)
            continue
        content = message.get("content")
        hit = False
        if isinstance(content, str):
            if len(content) > SHRINK_MIN and SHRINK_MARK not in content:
                message["content"], cut = shrink_text(content)
                saved_chars += cut
                hit = True
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    text = part["text"]
                    if len(text) > SHRINK_MIN and SHRINK_MARK not in text:
                        part["text"], cut = shrink_text(text)
                        saved_chars += cut
                        hit = True
        if hit:
            changed += 1
            out.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        else:
            out.append(line)
    before = len(raw)
    if not changed:
        kb = before / 1024.0
        return True, "Compacted: no long tool output found, nothing shortened (%.0f KB)." % kb, {
            "changed": 0, "before": before, "after": before}
    new = "\n".join(out).encode("utf-8", "surrogateescape")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = path.parent / "_backups"
    try:
        backup_dir.mkdir(exist_ok=True)
        backup = backup_dir / (path.name + ".before-shrink-" + stamp)
        suffix = 1
        while backup.exists():
            backup = backup_dir / (path.name + ".before-shrink-" + stamp + "-" + str(suffix))
            suffix += 1
        with open(backup, "wb") as handle:
            handle.write(raw)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as handle:
            handle.write(new)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except Exception:
        return False, "The thread file could not be compacted.", {}
    FILL_CACHE.pop(str(path), None)
    after_fill = thread_fill(path) or {}
    after = len(new)
    message = ("Compacted: shortened " + str(changed) + " tool output" + ("" if changed == 1 else "s")
               + ", %.0f KB → %.0f KB" % (before / 1024.0, after / 1024.0))
    before_tokens, after_tokens = before_fill.get("tokens"), after_fill.get("tokens")
    if isinstance(before_tokens, int) and isinstance(after_tokens, int):
        message += ", context about %s → %s tokens" % (before_tokens, after_tokens)
    message += "."
    return True, message, {"changed": changed, "before": before, "after": after, "saved_chars": saved_chars}


def thread_fill(path):
    try:
        stat = path.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
    except Exception:
        return None
    extra = []
    for name in ("models.json", "settings.json"):
        try:
            other = (PI_AGENT_DIR / name).stat()
            extra.append((other.st_mtime_ns, other.st_size))
        except Exception:
            extra.append(None)
    key = str(path)
    hit = FILL_CACHE.get(key)
    if hit and hit[0] == (sig, tuple(extra)):
        return hit[1]
    try:
        value = thread_fill_compute(path)
    except Exception:
        value = None
    FILL_CACHE[key] = ((sig, tuple(extra)), value)
    return value


def list_threads():
    titles = titles_load()
    out = []
    for tid, path in thread_files().items():
        info = read_thread(path)
        key = folder_key_for_cwd(info["cwd"])
        custom = titles.get(tid)
        named = isinstance(custom, str) and bool(custom.strip())
        if not info["turns"] and not named:
            continue
        try:
            used = path.stat().st_mtime
        except Exception:
            used = 0
        out.append({
            "id": tid,
            "title": custom if named else (short_text(info["first"]) or "(untitled)"),
            "custom_title": named,
            "folder": key,
            "folder_label": project_label(key) if key else str(info["cwd"] or "?"),
            "updated": used,
            "turns": info["turns"],
            "model": info["model"],
            "fill": thread_fill(path),
            **thread_compression(path),
        })
    out.sort(key=lambda item: item["updated"], reverse=True)
    return out


def threads_rev():
    parts = []
    for tid, path in sorted(thread_files().items()):
        try:
            stat = path.stat()
            parts.append("%s:%d:%d" % (tid, int(stat.st_mtime), stat.st_size))
        except Exception:
            pass
    try:
        parts.append("t:%d" % int(TITLES_FILE.stat().st_mtime))
    except Exception:
        pass
    return str(hash("|".join(parts)) & 0xffffffff)


def check_thread_id(tid):
    if not isinstance(tid, str) or not THREAD_ID_RE.match(tid):
        return None
    return thread_files().get(tid)


def thread_history(data):
    tid = data.get("id") if isinstance(data, dict) else None
    path = check_thread_id(tid)
    if path is None:
        return 400, {"error": "Unknown thread."}
    info = read_thread(path)
    key = folder_key_for_cwd(info["cwd"])
    titles = titles_load()
    title = titles.get(tid) if isinstance(titles.get(tid), str) and titles.get(tid).strip() else (short_text(info["first"]) or "(untitled)")
    return 200, {"ok": True, "id": tid, "title": title, "folder": key, "folder_label": project_label(key) if key else None,
                 "model": info["model"], "items": info["items"], "turns": info["turns"]}


def load_unread():
    """Return {folder_key: [thread_id, ...]}. Missing or invalid files count as empty."""
    try:
        data = json.loads(UNREAD_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for folder, ids in data.items():
        if not isinstance(folder, str) or not isinstance(ids, list):
            continue
        clean = []
        for tid in ids:
            if isinstance(tid, str) and tid and tid not in clean:
                clean.append(tid)
        if clean:
            out[folder] = clean
    return out


def save_unread(data):
    UNREAD_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = UNREAD_FILE.with_name(UNREAD_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(UNREAD_FILE))


def mark_unread(folder, thread_id):
    """Mark a thread unread. Failures are logged and never raised to the job."""
    try:
        if not isinstance(folder, str) or not folder or not isinstance(thread_id, str) or not thread_id:
            return
        with UNREAD_LOCK:
            data = load_unread()
            ids = list(data.get(folder) or [])
            if thread_id not in ids:
                ids.append(thread_id)
            data[folder] = ids
            save_unread(data)
    except Exception as exc:
        log("Could not mark thread unread: " + repr(exc))


def clear_unread(thread_id, folder=None):
    """Clear one thread's unread mark. Failures are logged and never raised."""
    try:
        if not isinstance(thread_id, str) or not thread_id:
            return
        with UNREAD_LOCK:
            data = load_unread()
            changed = False
            folders = [folder] if isinstance(folder, str) and folder in data else list(data)
            for key in folders:
                ids = [tid for tid in data.get(key) or [] if tid != thread_id]
                if ids != (data.get(key) or []):
                    changed = True
                if ids:
                    data[key] = ids
                elif key in data:
                    data.pop(key, None)
                    changed = True
            if changed:
                save_unread(data)
    except Exception as exc:
        log("Could not clear unread mark: " + repr(exc))


def unread_for_state(active_id=None):
    """Unread map for the UI, dropping IDs whose session file is gone."""
    files = thread_files()
    out = {}
    for folder, ids in load_unread().items():
        kept = [tid for tid in ids if tid in files or tid == active_id]
        if kept:
            out[folder] = kept
    return out


def thread_open(data):
    tid = data.get("id") if isinstance(data, dict) else None
    path = check_thread_id(tid)
    if path is None:
        return 400, {"error": "Unknown thread."}
    info = read_thread(path)
    key = folder_key_for_cwd(info["cwd"])
    if PI.running():
        return 409, {"error": "Pi is still working on a job."}
    if key is None:
        return 409, {"error": "The folder for this thread is not in the project list. It cannot be resumed here."}
    with PI.lock:
        if PI.job and PI.job.get("running"):
            return 409, {"error": "Pi is still working on a job."}
        PI.session = {"id": tid, "folder": key, "model": info["model"], "turns": info["turns"], "thread": True}
        PI.steps = []
        PI.text = ""
        PI.job = None
    clear_unread(tid, key)
    titles = titles_load()
    title = titles.get(tid) if isinstance(titles.get(tid), str) and titles.get(tid).strip() else (short_text(info["first"]) or "(untitled)")
    return 200, {"ok": True, "id": tid, "title": title, "folder": key, "folder_label": project_label(key),
                 "model": info["model"], "items": info["items"]}


def thread_rename(data):
    tid = data.get("id") if isinstance(data, dict) else None
    if check_thread_id(tid) is None:
        return 400, {"error": "Unknown thread."}
    title = data.get("title")
    if not isinstance(title, str):
        return 400, {"error": "Please enter a title."}
    title = " ".join(title.split())[:THREAD_TITLE_MAX]
    with TITLES_LOCK:
        titles = titles_load()
        if title:
            titles[tid] = title
        else:
            titles.pop(tid, None)
        titles_save(titles)
    return 200, {"ok": True}


def thread_delete(data):
    tid = data.get("id") if isinstance(data, dict) else None
    path = check_thread_id(tid)
    if path is None:
        return 400, {"error": "Unknown thread."}
    if PI.running():
        return 409, {"error": "Pi is still working on a job."}
    try:
        path.unlink()
    except Exception:
        return 500, {"error": "The thread could not be deleted."}
    with TITLES_LOCK:
        titles = titles_load()
        if tid in titles:
            titles.pop(tid, None)
            titles_save(titles)
    with PI.lock:
        if PI.session and PI.session.get("id") == tid:
            PI.session["missing"] = True
    clear_unread(tid)
    return 200, {"ok": True}


def clean_images(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None, "Invalid images"
    if len(raw) > PI_MAX_IMAGES:
        return None, "At most %s images per job" % PI_MAX_IMAGES
    clean = []
    total = 0
    for image in raw:
        if not isinstance(image, dict):
            return None, "Invalid image"
        mime = image.get("mimeType")
        data = image.get("data")
        if mime not in PI_IMAGE_MIMES:
            return None, "Only PNG, JPEG, GIF, and WebP images are allowed"
        if not isinstance(data, str) or not data:
            return None, "An image is missing or empty"
        try:
            raw_bytes = base64.b64decode(data, validate=True)
        except Exception:
            return None, "An image could not be read"
        if len(raw_bytes) > PI_MAX_IMAGE_BYTES:
            return None, "An image is too large (at most 5 MB)"
        total += len(raw_bytes)
        if total > PI_MAX_IMAGE_TOTAL:
            return None, "The images together are too large (at most 10 MB)"
        clean.append({"type": "image", "data": data, "mimeType": mime})
    return clean


def fmt_tokens(value):
    try:
        return "{:,}".format(int(value))
    except Exception:
        return str(value)


class PiRunner:
    def __init__(self, start_background=True):
        self.lock = threading.Lock()
        self.proc = None
        self.job = None
        self.seq = 0
        self.session = None
        self.steps = []
        self.text = ""
        self.output_size = 0
        self._routine_prev = None
        self._routine_key = None
        self._todo_prev = None
        self._todo_key = None
        self.queue = []
        self.qseq = 0
        self.queue_failures = []
        self._stop = threading.Event()
        if start_background:
            self._start_dispatcher()

    def snapshot(self):
        with self.lock:
            job = dict(self.job) if self.job else None
            sess = dict(self.session) if self.session else None
            steps = list(self.steps)
            text = self.text
            queued = []
            for item in self.queue:
                entry = {"qid": item.get("qid"), "kind": item.get("kind"), "queued": item.get("queued"),
                         "folder": item.get("folder")}
                if item.get("kind") in ("routine", "todo"):
                    entry["label"] = item.get("label") or ""
                    if item.get("kind") == "todo":
                        entry["todo_key"] = item.get("todo_key")
                        entry["write"] = bool(item.get("write"))
                else:
                    entry["label"] = str(item.get("prompt") or "")[:160]
                    entry["write"] = bool(item.get("write"))
                    entry["new"] = bool(item.get("new"))
                    entry["images"] = len(item.get("images") or []) > 0
                queued.append(entry)
            failures = [dict(item) for item in self.queue_failures]
        if sess:
            sess["folder_label"] = project_label(sess.get("folder"))
            try:
                path = thread_files().get(sess.get("id"))
                sess["fill"] = thread_fill(path) if path else {"tokens": 0, "limit": None, "percent": 0, "estimated": False}
                sess.update(thread_compression(path) if path else {"shrunk_count": 0, "compaction_count": 0, "compressed_count": 0})
            except Exception:
                sess["fill"] = None
        damaged = routines_check()
        model, label = selected_model()
        return {
            "running": bool(job and job.get("running")),
            "job": job,
            "session": sess,
            "steps": steps,
            "text": text,
            "threads_rev": threads_rev(),
            "folders": project_list(sess.get("folder") if sess else None),
            "routines": load_routines() if damaged is None else [],
            "routines_error": damaged,
            "todos": load_todos() if todos_check() is None else [],
            "todos_error": todos_check(),
            "unread": unread_for_state(sess.get("id") if sess else None),
            "queue": queued,
            "queue_failures": failures,
            "model": model,
            "model_label": label,
            "pi_bin": detect_pi_bin(),
            "pi_found": pi_available()[0],
            "thinking": thinking_level(),
            "folder_shortcut": (CONFIG.get("folder_shortcut") or "").strip(),
        }

    def running(self):
        with self.lock:
            return bool(self.job and self.job.get("running"))

    def _start_dispatcher(self):
        def loop():
            while not self._stop.is_set():
                time.sleep(2)
                try:
                    self._dispatch_queued()
                except Exception as exc:
                    log("Error in job dispatcher: " + repr(exc))
        threading.Thread(target=loop, daemon=True).start()

    def start_scheduler(self):
        def loop():
            while not self._stop.is_set():
                time.sleep(20)
                try:
                    self._routine_tick()
                except Exception as exc:
                    log("Error in routine scheduler: " + repr(exc))
                try:
                    self._todo_tick()
                except Exception as exc:
                    log("Error in ToDo scheduler: " + repr(exc))
        threading.Thread(target=loop, daemon=True).start()

    def _enqueue_request(self, prompt, images, folder, write, new):
        with self.lock:
            self.qseq += 1
            self.queue.append({"qid": self.qseq, "kind": "manual", "prompt": prompt, "images": images,
                               "folder": folder, "write": write, "new": new, "queued": now()})
            return 202, {"queued": True, "qid": self.qseq, "position": len(self.queue)}

    def _enqueue_routine(self, routine):
        folders = all_projects()
        folder = routine.get("folder")
        if not isinstance(folder, str) or folder not in folders:
            return 409, {"error": "The project for this routine is not configured."}, "no_folder"
        with self.lock:
            for item in self.queue:
                if item.get("kind") == "routine" and item.get("routine_key") == routine.get("key"):
                    return 202, {"queued": True, "qid": item["qid"]}, "queued"
            self.qseq += 1
            self.queue.append({"qid": self.qseq, "kind": "routine", "routine_key": routine.get("key"),
                               "label": str(routine.get("label") or "")[:ROUTINE_LABEL_MAX],
                               "folder": folder, "queued": now()})
            return 202, {"queued": True, "qid": self.qseq}, "queued"

    def _queue_fail(self, item, error):
        self.queue_failures.insert(0, {
            "qid": item.get("qid"),
            "text": ("Queue: job " + str(item.get("qid")) + " – " + str(error))[:300],
            "time": now(),
        })
        self.queue_failures = self.queue_failures[:5]

    def _dispatch_queued(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            while self.queue:
                if self.job and self.job.get("running"):
                    return
                item = self.queue.pop(0)
                if item.get("kind") == "routine":
                    self._dispatch_routine(item)
                    continue
                if item.get("kind") == "todo":
                    self._dispatch_todo(item)
                    continue
                status, answer = self._start_item(item.get("prompt") or "", item.get("images") or [],
                                                  item.get("folder"), bool(item.get("write")), bool(item.get("new")))
                if status != 202:
                    self._queue_fail(item, (answer or {}).get("error") or "The job could not be started.")
        finally:
            self.lock.release()

    def _dispatch_routine(self, item):
        key = item.get("routine_key")
        routine = None
        for candidate in load_routines():
            if candidate.get("key") == key:
                routine = candidate
                break
        if routine is None or not routine.get("active"):
            return
        status, _answer, reason = self._start_routine_go(routine)
        if status != 202:
            status_text = "skipped"
            try:
                routine_update(key, last_run=now(), last_status=status_text)
            except Exception as exc:
                log("Could not record skipped routine: " + repr(exc))

    def _todo_busy_locked(self, key):
        if self.job and self.job.get("running") and self.job.get("kind") == "todo" and self.job.get("todo") == key:
            return "running"
        for item in self.queue:
            if item.get("kind") == "todo" and item.get("todo_key") == key:
                return "queued"
        return None

    def todo_run(self, key, write=False):
        with TODOS_LOCK:
            todo = find_todo(key)
        if todo is None:
            return 404, {"error": "Unknown ToDo."}
        if not self.lock.acquire(blocking=False):
            return self._enqueue_todo_locked_retry(todo, write)
        try:
            with TODOS_LOCK:
                todo = find_todo(key)
            if todo is None:
                return 404, {"error": "Unknown ToDo."}
            if todo.get("status") == "done":
                return 409, {"error": "This ToDo has already been run."}
            state = self._todo_busy_locked(key)
            if state == "running":
                return 409, {"error": "This ToDo is already running."}
            if state == "queued":
                return 202, {"queued": True, "message": "This ToDo is already queued."}
            if self.job and self.job.get("running"):
                return self._enqueue_todo_held(todo, write)
            status, answer, _reason = self._start_todo_go(todo, write)
            return status, answer
        finally:
            self.lock.release()

    def _enqueue_todo_locked_retry(self, todo, write):
        if not self.lock.acquire(timeout=2):
            return 409, {"error": "Pi is busy. Try Run now again in a moment."}
        try:
            with TODOS_LOCK:
                current = find_todo(todo.get("key"))
            if current is None:
                return 404, {"error": "Unknown ToDo."}
            if current.get("status") == "done":
                return 409, {"error": "This ToDo has already been run."}
            state = self._todo_busy_locked(current.get("key"))
            if state == "running":
                return 409, {"error": "This ToDo is already running."}
            if state == "queued":
                return 202, {"queued": True, "message": "This ToDo is already queued."}
            if self.job and self.job.get("running"):
                return self._enqueue_todo_held(current, write)
            status, answer, _reason = self._start_todo_go(current, write)
            return status, answer
        finally:
            self.lock.release()

    def _enqueue_todo_held(self, todo, write):
        folder = todo.get("folder")
        if folder not in all_projects():
            return 409, {"error": "The project for this ToDo is not configured."}
        self.qseq += 1
        label = str(todo.get("title") or short_text(todo.get("text") or "", 60))
        self.queue.append({
            "qid": self.qseq, "kind": "todo", "todo_key": todo.get("key"),
            "label": label[:TODO_TITLE_MAX], "folder": folder, "write": bool(write),
            "auto": bool(todo.get("_auto")), "queued": now(),
        })
        return 202, {"queued": True, "qid": self.qseq}

    def _dispatch_todo(self, item):
        key = item.get("todo_key")
        with TODOS_LOCK:
            todo = find_todo(key)
        if todo is None or todo.get("status") == "done":
            return
        status, answer, _reason = self._start_todo_go(todo, bool(item.get("write")), bool(item.get("auto")))
        if status != 202:
            err = (answer or {}).get("error") or "The ToDo could not be started."
            self._queue_fail(item, err)
            if item.get("auto"):
                todo_update(key, last_error=str(err)[:300], error_at=now())

    def _todo_tick(self):
        damaged = todos_check()
        if damaged:
            log("ToDo scheduler: " + damaged)
            return
        for todo in load_todos():
            if todo.get("status") == "done" or todo.get("consumed"):
                continue
            ts = todo_due_ts(todo)
            if ts is None or now() < ts:
                continue
            self._todo_fire(todo.get("key"))

    def _todo_fire(self, key):
        """Start a due ToDo once. The due time is consumed before the run starts."""
        if not self.lock.acquire(blocking=False):
            # Pi is busy or the runner lock is held. Queue after consuming the due time.
            if not self.lock.acquire(timeout=2):
                return
        try:
            with TODOS_LOCK:
                todos = load_todos()
                todo = None
                for item in todos:
                    if item.get("key") == key:
                        todo = item
                        break
                if todo is None or todo.get("status") == "done" or todo.get("consumed"):
                    return
                ts = todo_due_ts(todo)
                if ts is None or now() < ts:
                    return
                write = todo.get("allow_write")
                if not isinstance(write, bool):
                    return
                due = todo.get("due")
                todo["consumed"] = now()
                try:
                    save_todos(todos)
                except Exception as exc:
                    log("Could not consume ToDo schedule: " + repr(exc))
                    return
            # Re-check that the schedule was not changed after we consumed it.
            with TODOS_LOCK:
                current = find_todo(key)
            if current is None or current.get("due") != due or current.get("allow_write") is not write:
                return
            if self.job and self.job.get("running") or self._todo_busy_locked(key):
                current = dict(current)
                current["_auto"] = True
                status, answer = self._enqueue_todo_held(current, write)
            else:
                status, answer, _reason = self._start_todo_go(current, write, True)
            if status not in (200, 202):
                err = (answer or {}).get("error") or "The automatic ToDo start failed."
                todo_update(key, last_error=str(err)[:300], error_at=now())
        finally:
            self.lock.release()

    def _start_todo_go(self, todo, write=False, auto=False):
        model, desc = selected_model()
        folders = all_projects()
        folder = todo.get("folder")
        if folder not in folders:
            return 409, {"error": "The project for this ToDo is not configured."}, "no_folder"
        path = folders[folder][1]
        if not path.is_dir():
            return 409, {"error": "The folder " + folders[folder][0] + " is missing."}, "no_folder"
        prompt = str(todo.get("text") or "")
        short = str(todo.get("title") or "").strip() or short_text(prompt, 60)
        sess = {"id": "pibot-" + uuid.uuid4().hex[:16], "folder": folder, "model": model, "turns": 0}
        try:
            proc = subprocess.Popen(pi_command(sess["id"], write), cwd=str(path), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                    close_fds=True, env=pi_env())
        except Exception as exc:
            return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}, "start"
        self.proc = proc
        self.seq += 1
        self.steps = []
        self.text = ""
        self.output_size = 0
        self._todo_prev = self.session
        self._todo_key = todo.get("key")
        self.session = sess
        try:
            with TITLES_LOCK:
                titles = titles_load()
                titles[sess["id"]] = "ToDo: " + short[:60] + " · " + time.strftime("%Y-%m-%d %H:%M")
                titles_save(titles)
        except Exception as exc:
            log("Could not save ToDo thread title: " + repr(exc))
        self.job = {"id": self.seq, "running": True, "folder": folder, "model": model, "model_label": desc,
                    "write": write, "session": sess["id"], "started": now(), "result": None, "message": "",
                    "activity": "ToDo “" + short + "” is running…", "kind": "todo",
                    "todo": todo.get("key"), "auto": bool(auto), "prompt": prompt[:2000]}
        threading.Thread(target=self._read, args=(proc, self.seq), daemon=True).start()
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
        except Exception:
            pass
        return 202, {"started": True, "job_id": self.seq, "session": sess["id"], "model": desc}, "ok"

    def todo_create(self):
        if not self.lock.acquire(blocking=False):
            return 409, {"error": "Pi is already working on a job."}
        try:
            if self.job and self.job.get("running"):
                return 409, {"error": "Pi is already working on a job."}
            sess = self.session
            if not sess or sess.get("missing") or sess["id"] not in thread_files():
                return 409, {"error": "No thread is open. Open the thread whose chat should become a ToDo."}
            model, desc = selected_model()
            folder = sess.get("folder")
            folders = all_projects()
            if folder not in folders:
                return 409, {"error": "The project for this thread is not configured."}
            path = folders[folder][1]
            if not path.is_dir():
                return 409, {"error": "The folder " + folders[folder][0] + " is missing."}
            try:
                args = pi_command(sess["id"], False)
            except Exception as exc:
                return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}
            status, err = self._start_proc(args, path, TODO_CREATE_PROMPT)
            if status != 202:
                return status, err
            proc = err
            self.seq += 1
            self.steps = []
            self.text = ""
            self.output_size = 0
            sess["model"] = model
            self.job = {"id": self.seq, "running": True, "folder": folder, "model": model, "model_label": desc,
                        "write": False, "session": sess["id"], "started": now(), "result": None, "message": "",
                        "activity": "Pi is creating a ToDo from this chat…",
                        "kind": "todo_create", "prompt": TODO_CREATE_PROMPT}
            threading.Thread(target=self._read, args=(proc, self.seq), daemon=True).start()
            return 202, {"started": True, "job_id": self.seq, "session": sess["id"], "model": desc}
        finally:
            self.lock.release()

    def request(self, data):
        if not isinstance(data, dict):
            return 400, {"error": "Invalid request"}
        prompt = data.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return 400, {"error": "Please enter a prompt"}
        prompt = prompt.strip()
        if len(prompt) > PI_MAX_PROMPT:
            return 400, {"error": "The prompt is too long"}
        images = clean_images(data.get("images"))
        if isinstance(images, tuple):
            return 400, {"error": images[1]}
        folder = data.get("folder")
        folders = all_projects()
        if not isinstance(folder, str) or folder not in folders:
            return 400, {"error": "Unknown project"}
        write = data.get("write", False)
        if not isinstance(write, bool):
            return 400, {"error": "Invalid permissions"}
        new = data.get("new", False)
        if not isinstance(new, bool):
            return 400, {"error": "Invalid request"}
        status, answer, busy = self._request_start(prompt, images, folder, write, new)
        if busy:
            return self._enqueue_request(prompt, images, folder, write, new)
        return status, answer

    def _request_start(self, prompt, images, folder, write, new):
        if not self.lock.acquire(blocking=False):
            return 409, {"error": "Pi is already working on a job."}, True
        try:
            if self.job and self.job.get("running"):
                return 409, {"error": "Pi is already working on a job."}, True
            status, answer = self._start_item(prompt, images, folder, write, new)
            return status, answer, False
        finally:
            self.lock.release()

    def _start_item(self, prompt, images, folder, write, new):
        model, desc = selected_model()
        image_support = None
        if images:
            image_support = live_image_support(model)
            if image_support is None:
                image_support = model_supports_image(model)
        if images and image_support is False:
            return 409, {"error": "The selected model (%s) does not accept images." % desc}
        folders = all_projects()
        if folder not in folders:
            return 409, {"error": "The project for this job is not configured."}
        path = folders[folder][1]
        if not path.is_dir():
            return 409, {"error": "The folder " + folders[folder][0] + " is missing."}
        sess = self.session
        if sess and sess.get("thread") and not new and sess.get("folder") != folder:
            label = project_label(sess.get("folder"))
            return 409, {"error": "The open thread belongs to project " + label + ". A thread stays in its folder. "
                         "Open a new thread to work in another project."}
        if sess and not new and sess.get("missing"):
            return 409, {"error": "This thread is no longer available. Please start a new thread."}
        if new or not sess or sess.get("folder") != folder:
            sess = {"id": "pibot-" + uuid.uuid4().hex[:16], "folder": folder, "model": model, "turns": 0}
            self.session = sess
            self.steps = []
            self.text = ""
        SESSION_DIR.mkdir(parents=True, exist_ok=True)
        rpc = bool(images)
        if images:
            images = [resize_image(image) for image in images]
        try:
            args = pi_command(sess["id"], write, rpc=rpc)
            proc = subprocess.Popen(args, cwd=str(path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, close_fds=True, env=pi_env())
        except Exception as exc:
            return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}
        self.proc = proc
        self.seq += 1
        self.steps = []
        self.text = ""
        self.output_size = 0
        sess["model"] = model
        self.job = {"id": self.seq, "running": True, "folder": folder, "model": model, "model_label": desc,
                    "write": write, "session": sess["id"], "started": now(), "result": None, "message": "",
                    "activity": "Pi is starting…", "prompt": prompt[:2000]}
        threading.Thread(target=self._read, args=(proc, self.seq), daemon=True).start()
        try:
            if rpc:
                cmd = json.dumps({"id": "job", "type": "prompt", "message": prompt, "images": images},
                                 ensure_ascii=False).encode("utf-8")
                proc.stdin.write(cmd + b"\n")
                proc.stdin.flush()
            else:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()
        except Exception:
            pass
        return 202, {"started": True, "job_id": self.seq, "session": sess["id"], "model": desc}

    def remember(self, data):
        if not isinstance(data, dict):
            return 400, {"error": "Invalid request"}
        write = data.get("write", False)
        if not isinstance(write, bool):
            return 400, {"error": "Invalid permissions"}
        if not write:
            return 409, {"error": "Remember & Compact needs write permission because Pi updates AGENTS.md. "
                         "Turn on Allow writes."}
        if not self.lock.acquire(blocking=False):
            return 409, {"error": "Pi is already working on a job."}
        try:
            if self.job and self.job.get("running"):
                return 409, {"error": "Pi is already working on a job."}
            sess = self.session
            if not sess or sess.get("missing") or sess["id"] not in thread_files():
                return 409, {"error": "No thread is open. Open a thread or send a prompt first."}
            model, desc = selected_model()
            folder = sess.get("folder")
            folders = all_projects()
            if folder not in folders:
                return 409, {"error": "The project for this thread is not configured."}
            path = folders[folder][1]
            if not path.is_dir():
                return 409, {"error": "The folder " + folders[folder][0] + " is missing."}
            try:
                remember_args = pi_command(sess["id"], True)
            except Exception as exc:
                return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}
            status, err = self._start_proc(remember_args, path, REMEMBER_PROMPT)
            if status != 202:
                return status, err
            proc = err
            self.seq += 1
            self.steps = []
            self.text = ""
            self.output_size = 0
            sess["model"] = model
            self.job = {"id": self.seq, "running": True, "folder": folder, "model": model, "model_label": desc,
                        "write": True, "session": sess["id"], "started": now(), "result": None, "message": "",
                        "activity": "Step 1 of 2: Pi is saving the important notes to AGENTS.md…",
                        "kind": "remember", "phase": "remember", "prompt": REMEMBER_PROMPT,
                        "step1": "Step 1 of 2: Pi is saving the important notes to AGENTS.md…"}
            threading.Thread(target=self._read, args=(proc, self.seq), daemon=True).start()
            return 202, {"started": True, "job_id": self.seq, "session": sess["id"], "model": desc}
        finally:
            self.lock.release()

    def _routine_tick(self):
        damaged = routines_check()
        if damaged:
            log("Routine scheduler: " + damaged)
            return
        for routine in load_routines():
            if not routine.get("active"):
                continue
            sched = routine_sched_ts(routine)
            if sched is None:
                continue
            try:
                last = float(routine.get("last_run") or 0)
            except Exception:
                last = 0
            if last >= sched:
                continue
            ts = now()
            if ts < sched:
                continue
            if ts - sched <= ROUTINE_GRACE:
                status, _answer, reason = self._start_routine(routine)
                if status != 202:
                    if reason == "busy":
                        status_text = "skipped (busy)"
                    else:
                        status_text = "skipped"
                    routine_update(routine.get("key"), last_run=ts, last_status=status_text)
            else:
                routine_update(routine.get("key"), last_run=ts, last_status="missed")

    def routine_run(self, key):
        for routine in load_routines():
            if routine.get("key") == key:
                status, answer, _reason = self._start_routine(routine)
                return status, answer
        return 404, {"error": "Unknown routine."}

    def _start_routine(self, routine):
        status, answer, reason = self._try_start_routine(routine)
        if reason == "busy":
            return self._enqueue_routine(routine)
        return status, answer, reason

    def _try_start_routine(self, routine):
        if not self.lock.acquire(blocking=False):
            return 409, {"error": "Pi is already working on a job."}, "busy"
        try:
            if self.job and self.job.get("running"):
                return 409, {"error": "Pi is already working on a job."}, "busy"
            return self._start_routine_go(routine)
        finally:
            self.lock.release()

    def _start_routine_go(self, routine):
        model, desc = selected_model()
        folders = all_projects()
        folder = routine.get("folder")
        if folder not in folders:
            return 409, {"error": "The project for this routine is not configured."}, "no_folder"
        path = folders[folder][1]
        if not path.is_dir():
            return 409, {"error": "The folder " + folders[folder][0] + " is missing."}, "no_folder"
        prompt = str(routine.get("prompt") or "")
        label = str(routine.get("label") or "")
        write = bool(routine.get("allow_write"))
        sess = {"id": "pibot-" + uuid.uuid4().hex[:16], "folder": folder, "model": model, "turns": 0}
        try:
            proc = subprocess.Popen(pi_command(sess["id"], write), cwd=str(path), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                                    close_fds=True, env=pi_env())
        except Exception as exc:
            return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}, "start"
        self.proc = proc
        self.seq += 1
        self.steps = []
        self.text = ""
        self.output_size = 0
        self._routine_prev = self.session
        self._routine_key = routine.get("key")
        self.session = sess
        try:
            with TITLES_LOCK:
                titles = titles_load()
                titles[sess["id"]] = "Routine: " + label[:60] + " · " + time.strftime("%Y-%m-%d %H:%M")
                titles_save(titles)
        except Exception as exc:
            log("Could not save routine thread title: " + repr(exc))
        self.job = {"id": self.seq, "running": True, "folder": folder, "model": model, "model_label": desc,
                    "write": write, "session": sess["id"], "started": now(), "result": None, "message": "",
                    "activity": "Routine “" + label + "” is running…", "kind": "routine",
                    "routine": routine.get("key"), "prompt": prompt[:2000]}
        threading.Thread(target=self._read, args=(proc, self.seq), daemon=True).start()
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
        except Exception:
            pass
        routine_update(routine.get("key"), last_run=now(), last_status="started")
        mark_unread(folder, sess["id"])
        return 202, {"started": True, "job_id": self.seq, "session": sess["id"], "model": desc}, "ok"

    def _start_proc(self, args, path, prompt=None):
        try:
            proc = subprocess.Popen(args, cwd=str(path), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True, close_fds=True, env=pi_env())
        except Exception as exc:
            return 500, {"error": pibot_check.format_run_error("Pi could not be started.", str(exc))}
        self.proc = proc
        if prompt is not None:
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()
            except Exception:
                pass
        return 202, proc

    def new_conversation(self, data=None):
        if self.running():
            return 409, {"error": "Pi is still working on a job."}
        title = data.get("title") if isinstance(data, dict) else None
        folder = data.get("folder") if isinstance(data, dict) else None
        if isinstance(title, str) and title.strip():
            title = " ".join(title.split())[:THREAD_TITLE_MAX]
            folders = all_projects()
            if not isinstance(folder, str) or folder not in folders:
                return 400, {"error": "Unknown project"}
            path = folders[folder][1]
            if not path.is_dir():
                return 409, {"error": "The folder " + folders[folder][0] + " is missing."}
            tid = "pibot-" + uuid.uuid4().hex[:16]
            stamp_dt = dt.datetime.now(dt.timezone.utc)
            stamp = stamp_dt.strftime("%Y-%m-%dT%H-%M-%S-") + ("%03dZ" % (stamp_dt.microsecond // 1000))
            header = {"type": "session", "version": 3, "id": tid,
                      "timestamp": stamp_dt.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03dZ" % (stamp_dt.microsecond // 1000)),
                      "cwd": os.path.realpath(str(path))}
            try:
                SESSION_DIR.mkdir(exist_ok=True)
                with open(SESSION_DIR / (stamp + "_" + tid + ".jsonl"), "x", encoding="utf-8") as handle:
                    handle.write(json.dumps(header, ensure_ascii=False) + "\n")
                with TITLES_LOCK:
                    titles = titles_load()
                    titles[tid] = title
                    titles_save(titles)
            except Exception:
                return 500, {"error": "The thread could not be created."}
            with self.lock:
                self.session = {"id": tid, "folder": folder, "model": None, "turns": 0, "thread": True}
                self.steps = []
                self.text = ""
                self.job = None
            return 200, {"ok": True, "id": tid, "title": title, "folder": folder}
        with self.lock:
            self.session = None
            self.steps = []
            self.text = ""
            if self.job:
                self.job = None
        return 200, {"ok": True}

    def _add_step(self, text):
        with self.lock:
            self.steps.append(text[:300])
            self.steps = self.steps[-40:]
            if self.job:
                if self.job.get("kind") == "remember" and self.job.get("phase") == "remember":
                    self.job["activity"] = self.job.get("step1", "") + " " + text[:250]
                else:
                    self.job["activity"] = text[:300]

    def _read(self, proc, seq):
        try:
            while True:
                chunk = proc.stdout.readline()
                if not chunk:
                    break
                self.output_size += len(chunk)
                line = chunk.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line.decode("utf-8", "replace"))
                except Exception:
                    continue
                self._event(event)
        except Exception as exc:
            log("Error while reading Pi output: " + repr(exc))
        rc = proc.wait()
        try:
            err = proc.stderr.read().decode("utf-8", "replace")
        except Exception:
            err = ""
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        with self.lock:
            if not self.job or self.job.get("id") != seq:
                return
            if self.job.get("running"):
                if self.job.get("stopped"):
                    self.job.update(running=False, result="stopped",
                                    message=self.job.get("message_after") or "Stopped.", activity="")
                elif self.job.get("prompt_error"):
                    self.job.update(running=False, result="error",
                                    message=pibot_check.format_run_error("Pi rejected the prompt.", self.job["prompt_error"]),
                                    activity="")
                else:
                    detail = self._collect_error_detail("")
                    if self.job.get("pi_error") or self.job.get("error_seen") or detail:
                        message = pibot_check.format_run_error(
                            "Pi could not complete the request.",
                            self.job.get("pi_error") or detail or err,
                        )
                        self.job.update(running=False, result="error", message=message, activity="")
                    elif rc == 0 and self.text.strip():
                        self.job.update(running=False, result="ok", message="Done.", activity="")
                    elif rc == 0:
                        self.job.update(running=False, result="error",
                                        message=pibot_check.format_run_error(
                                            "Pi finished without an answer.",
                                            err.strip()[-500:] if err.strip() else "The model returned no text.",
                                        ),
                                        activity="")
                    else:
                        summary = "Pi exited with an error."
                        low = (err or "").lower()
                        if "not found" in low or "no such file" in low:
                            summary = "Pi could not be started."
                        self.job.update(running=False, result="error",
                                        message=pibot_check.format_run_error(summary, err.strip()[-800:] or ("exit code %s" % rc)),
                                        activity="")
                self.job["finished"] = now()
                if self.session is not None:
                    path = thread_files().get(self.session.get("id"))
                    if path is not None:
                        self.session["turns"] = read_thread(path).get("turns") or self.session.get("turns", 0)
                    elif self.job.get("result") == "ok":
                        self.session["turns"] = self.session.get("turns", 0) + 1
                if self.job.get("kind") == "remember":
                    step1_text = self.text.strip()
                    if self.job.get("error_seen") or self.job.get("pi_error"):
                        self.job.update(result="error", message=pibot_check.format_run_error(
                            "Pi reported an error while saving notes.",
                            self.job.get("pi_error") or "",
                        ))
                    self.job["remember_text"] = step1_text
                    if self.job.get("result") == "ok":
                        self.job.update(running=True, result=None, phase="compact", finished=None,
                                        activity="Step 2 of 2: Pi is compacting the thread…")
                        self.proc = None
                        threading.Thread(target=self._finish_remember, args=(seq, step1_text), daemon=True).start()
                        return
                    prefix = "Stopped while saving notes. " if self.job.get("result") == "stopped" else "Saving notes did not finish cleanly. "
                    self.job["message"] = prefix + "The thread was not compacted."
                if self.job.get("kind") == "routine":
                    try:
                        routine_update(self.job.get("routine"), last_run=self.job.get("finished") or now(),
                                       last_status={"ok": "done", "error": "error",
                                                     "stopped": "stopped"}.get(self.job.get("result"), "finished"))
                    except Exception as exc:
                        log("Could not record routine result: " + repr(exc))
                    if self._routine_key and self.session and self.session.get("id") == self.job.get("session"):
                        self.session = self._routine_prev
                    self._routine_prev = None
                    self._routine_key = None
                if self.job.get("kind") == "todo":
                    if self.job.get("result") == "ok":
                        todo_update(self.job.get("todo"), status="done", completed=self.job.get("finished") or now())
                    elif self.job.get("result") in ("error", "stopped"):
                        message = self.job.get("message") or "The ToDo run failed."
                        if "remains open" not in message:
                            self.job["message"] = message + " The ToDo remains open."
                        if self.job.get("auto"):
                            todo_update(self.job.get("todo"), last_error=str(self.job.get("message") or message)[:300],
                                        error_at=self.job.get("finished") or now())
                            if self.job.get("session"):
                                mark_unread(self.job.get("folder"), self.job.get("session"))
                    if self._todo_key and self.session and self.session.get("id") == self.job.get("session"):
                        self.session = self._todo_prev
                    self._todo_prev = None
                    self._todo_key = None
                if self.job.get("kind") == "todo_create":
                    if self.job.get("result") == "ok":
                        title, text = todo_split(self.text)
                        if not text:
                            self.job.update(result="error", message="Pi did not return a ToDo summary.")
                        elif todos_check() is not None:
                            self.job.update(result="error", message=todos_check())
                        else:
                            sess = self.session or {}
                            try:
                                with TODOS_LOCK:
                                    todos = load_todos()
                                    todos.append({
                                        "key": uuid.uuid4().hex[:16],
                                        "title": title,
                                        "text": text[:TODO_TEXT_MAX],
                                        "folder": sess.get("folder") or self.job.get("folder"),
                                        "thread": sess.get("id"),
                                        "created": now(),
                                        "status": "open",
                                        "completed": None,
                                    })
                                    save_todos(todos)
                                self.job["message"] = "ToDo created: " + short_text(title or text, 60)
                            except Exception:
                                self.job.update(result="error", message="The ToDo could not be saved.")
                if self.job.get("result") == "ok" and self.job.get("kind") != "remember":
                    mark_unread(self.job.get("folder"), self.job.get("session"))
            self.proc = None
        self._dispatch_queued()

    def _finish_remember(self, seq, step1_text):
        with self.lock:
            sess = dict(self.session) if self.session else {}
            stopped = bool(self.job and self.job.get("id") == seq and self.job.get("stopped"))
        path = thread_files().get(sess.get("id"))
        if stopped:
            result, message = "stopped", ""
        elif path is None:
            result, message = "error", "The thread file was not found."
        else:
            ok, message, _info = shrink_thread(path)
            result = "ok" if ok else "error"
        with self.lock:
            if not self.job or self.job.get("id") != seq:
                return
            head = "Saved." + (" Pi: " + step1_text if step1_text else "")
            if result == "stopped":
                final = "Saved, but compacting was stopped."
            elif result == "error":
                final = "Saved. Compacting failed: " + message
            else:
                final = "Saved. " + message
            self.job.update(running=False, result="stopped" if result == "stopped" else ("error" if result == "error" else "ok"),
                            message=final, activity="", finished=now(), phase="done")
            self.text = head + "\n\n" + message
            if self.job.get("result") == "ok":
                mark_unread(self.job.get("folder"), self.job.get("session"))
        self._dispatch_queued()

    def _event(self, event):
        kind = event.get("type")
        if kind == "agent_settled":
            self._close_stdin()
        elif kind == "response" and event.get("command") == "prompt" and event.get("success") is False:
            err = str(event.get("error") or "unknown error")[:500]
            with self.lock:
                if self.job:
                    self.job["prompt_error"] = err
            self._close_stdin()
        elif kind in ("error", "agent_error"):
            err = str(event.get("error") or event.get("message") or event.get("errorMessage") or "unknown error")[:800]
            with self.lock:
                if self.job:
                    self.job["error_seen"] = True
                    self.job["pi_error"] = err
        elif kind == "message_update":
            sub = event.get("assistantMessageEvent") or {}
            if sub.get("type") == "text_delta":
                delta = str(sub.get("delta") or "")
                with self.lock:
                    if len(self.text) < PI_MAX_OUTPUT:
                        self.text += delta
        elif kind == "tool_execution_start":
            name = str(event.get("toolName") or "tool")
            args = event.get("args") if isinstance(event.get("args"), dict) else {}
            detail = args.get("path") or args.get("command") or args.get("pattern") or ""
            self._add_step(name + (": " + str(detail) if detail else ""))
        elif kind == "tool_execution_end":
            if event.get("isError"):
                name = str(event.get("toolName") or "tool")
                self._add_step(name + " – not possible or failed")
        elif kind == "message_end":
            message = event.get("message") or {}
            if isinstance(message, dict) and message.get("role") == "assistant":
                if message.get("stopReason") in ("error", "aborted") or message.get("errorMessage"):
                    err = str(message.get("errorMessage") or message.get("stopReason") or "Pi reported an error")[:800]
                    with self.lock:
                        if self.job:
                            self.job["error_seen"] = True
                            self.job["pi_error"] = err
                content = message.get("content")
                if isinstance(content, list):
                    final = "".join(str(part.get("text") or "") for part in content
                                    if isinstance(part, dict) and part.get("type") == "text")
                    if final.strip():
                        with self.lock:
                            self.text = final[:PI_MAX_OUTPUT]

    def _collect_error_detail(self, stderr):
        # Caller already holds self.lock.
        detail = str((self.job or {}).get("pi_error") or "")
        session_id = (self.job or {}).get("session") or ((self.session or {}).get("id"))
        if not detail and session_id:
            detail = latest_session_error(session_id)
        return detail

    def _close_stdin(self):
        with self.lock:
            proc = self.proc
        if proc is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass

    @staticmethod
    def _kill_group(proc, sig):
        try:
            os.killpg(proc.pid, sig)
        except Exception:
            try:
                proc.send_signal(sig)
            except Exception:
                pass

    def _stop_proc(self, proc, message=None):
        self._kill_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except Exception:
            self._kill_group(proc, signal.SIGKILL)
        if message:
            with self.lock:
                if self.job and self.job.get("running"):
                    self.job["stopped"] = True
                    self.job["message_after"] = message

    def stop(self):
        with self.lock:
            proc = self.proc
            running = bool(self.job and self.job.get("running"))
            if running:
                self.job["stopped"] = True
        if not running or proc is None:
            return False
        self._stop_proc(proc)
        return True


def assistant_error_text(message):
    """Return the error from one assistant message, or an empty string."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return ""
    if message.get("stopReason") == "aborted":
        return ""
    if message.get("stopReason") == "error" or message.get("errorMessage"):
        return str(message.get("errorMessage") or "Pi reported an error.").strip()
    return ""


def latest_session_error(session_id):
    """Error of the last assistant message in the latest turn, if any."""
    path = thread_files().get(session_id)
    if path is None:
        return ""
    last = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    for line in lines:
        try:
            entry = json.loads(line)
        except Exception:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(message, dict):
            continue
        if message.get("role") == "user":
            last = None
        elif message.get("role") == "assistant":
            last = message
    return assistant_error_text(last) if last is not None else ""


def snapshot():
    return {"pi": PI.snapshot() if PI else {}, "host": CONFIG.get("host"), "port": BOUND_PORT}


def port_free(host, port):
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


class PiBotServer(ThreadingHTTPServer):
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "PiToresk/1.0"

    def log_message(self, fmt, *args):
        return

    def json_response(self, data, status=200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_bytes(self, raw, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def read_json(self, max_bytes=65536):
        length = integer(self.headers.get("Content-Length"))
        if length <= 0 or length > max_bytes:
            raise ValueError("Invalid request size")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/pi.html"):
            self.send_bytes((ROOT / "pi.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/manifest.webmanifest":
            raw = json.dumps({
                "name": "PiToresk",
                "short_name": "PiToresk",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#07100f",
                "theme_color": "#07100f",
                "icons": [
                    {"src": "/pi-icon-180.png", "sizes": "180x180", "type": "image/png"},
                    {"src": "/pi-icon-512.png", "sizes": "512x512", "type": "image/png"},
                ],
            }, ensure_ascii=False).encode("utf-8")
            self.send_bytes(raw, "application/manifest+json; charset=utf-8")
        elif path in ("/pi-icon-180.png", "/pi-icon-512.png"):
            icon = ROOT / path.lstrip("/")
            if not icon.is_file():
                self.json_response({"error": "Not found"}, 404)
                return
            self.send_bytes(icon.read_bytes(), "image/png")
        elif path == "/api/state":
            self.json_response(snapshot())
        elif path == "/api/check":
            try:
                self.json_response(pibot_check.collect_status(CONFIG_PATH, timeout=1.5))
            except Exception as exc:
                self.json_response({"error": "The environment check failed: " + str(exc)}, 500)
        elif path == "/api/pi/threads":
            self.json_response({"threads": list_threads()})
        elif path == "/api/pi/thinking":
            self.json_response({"level": thinking_level()})
        elif path == "/api/pi/folder/browse":
            if not host_ok(self):
                self.json_response({"error": "This request is not allowed"}, 403)
                return
            query = parse_qs(urlparse(self.path).query)
            raw = (query.get("path") or [""])[0]
            status, answer = folder_browse(raw)
            self.json_response(answer, status)
        elif path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            try:
                self.wfile.write(b"retry: 2000\n\n")
                while True:
                    payload = json.dumps(snapshot(), ensure_ascii=False)
                    self.wfile.write(("data: " + payload + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(0.8)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
        else:
            self.json_response({"error": "Not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path in ("/api/pi/thread/open", "/api/pi/thread/history", "/api/pi/thread/rename", "/api/pi/thread/delete",
                    "/api/pi/folder/add", "/api/pi/folder/remove",
                    "/api/pi/folder/rename", "/api/pi/folder/delete", "/api/pi/folder/create",
                    "/api/pi/thinking"):
            if not origin_ok(self):
                self.json_response({"error": "This request is not allowed"}, 403)
                return
            try:
                data = self.read_json()
            except Exception:
                self.json_response({"error": "Invalid request"}, 400)
                return
            mapping = {
                "/api/pi/thread/open": thread_open,
                "/api/pi/thread/history": thread_history,
                "/api/pi/thread/rename": thread_rename,
                "/api/pi/thread/delete": thread_delete,
                "/api/pi/folder/add": folder_add,
                "/api/pi/folder/remove": folder_delete,
                "/api/pi/folder/rename": folder_rename,
                "/api/pi/folder/delete": folder_delete,
                "/api/pi/folder/create": folder_create,
                "/api/pi/thinking": thinking_api,
            }
            status, answer = mapping[path](data)
            self.json_response(answer, status)
            return
        if path in ("/api/pi", "/api/pi/stop", "/api/pi/new", "/api/pi/remember", "/api/pi/routines", "/api/pi/todos"):
            if not origin_ok(self):
                self.json_response({"error": "This request is not allowed"}, 403)
                return
            if path == "/api/pi/stop":
                self.json_response({"stopped": PI.stop()})
                return
            if path == "/api/pi/remember":
                try:
                    data = self.read_json()
                except Exception:
                    self.json_response({"error": "Invalid request"}, 400)
                    return
                status, answer = PI.remember(data)
                self.json_response(answer, status)
                return
            if path == "/api/pi/todos":
                try:
                    data = self.read_json()
                except Exception:
                    self.json_response({"error": "Invalid request"}, 400)
                    return
                status, answer = todos_api(data)
                self.json_response(answer, status)
                return
            if path == "/api/pi/routines":
                try:
                    data = self.read_json()
                except Exception:
                    self.json_response({"error": "Invalid request"}, 400)
                    return
                status, answer = routines_api(data)
                self.json_response(answer, status)
                return
            if path == "/api/pi/new":
                try:
                    ndata = self.read_json() if integer(self.headers.get("Content-Length")) > 0 else None
                except Exception:
                    ndata = None
                status, answer = PI.new_conversation(ndata)
                self.json_response(answer, status)
                return
            try:
                data = self.read_json(PI_MAX_REQUEST_BYTES)
            except Exception:
                self.json_response({"error": "Invalid request"}, 400)
                return
            status, answer = PI.request(data)
            self.json_response(answer, status)
            return
        if path == "/api/pibot/restart":
            if not origin_ok(self):
                self.json_response({"ok": False, "error": "This request is not allowed"}, 403)
                return
            if PI.running():
                self.json_response({"ok": False, "error": "Pi is working. Restart after the current job finishes."}, 409)
                return
            script = ROOT / "restart.sh"
            if not script.is_file():
                self.json_response({"ok": False, "error": "The restart script restart.sh is missing."}, 500)
                return
            env = pi_env()
            env["PIBOT_HOST"] = str(CONFIG.get("host") or DEFAULT_HOST)
            env["PIBOT_PORT"] = str(BOUND_PORT)
            if CONFIG_PATH:
                env["PIBOT_CONFIG"] = str(CONFIG_PATH)
            env["PIBOT_DATA_DIR"] = str(DATA_DIR)
            try:
                subprocess.Popen(["/bin/sh", str(script)], cwd=str(ROOT), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env=env)
            except OSError as exc:
                self.json_response({"ok": False, "error": "Restart could not be started: " + str(exc)}, 500)
                return
            self.json_response({"ok": True, "restarting": True}, 202)
            return
        self.json_response({"error": "Not found"}, 404)


def init_app(cfg, start_background=True, start_scheduler=False):
    global PI, BOUND_HOSTS, BOUND_PORT
    apply_config(cfg)
    seed_default_project()
    PI = PiRunner(start_background=start_background)
    if start_scheduler:
        PI.start_scheduler()
    BOUND_HOSTS = {cfg.get("host") or DEFAULT_HOST, "127.0.0.1", "localhost"}
    BOUND_PORT = integer(cfg.get("port"), DEFAULT_PORT)
    return PI


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="PiToresk: a local web UI for the Pi coding agent")
    parser.add_argument("--host", default=None, help="Bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Port (default 8760)")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--data-dir", default=None, help="Directory for sessions, projects, and routines")
    parser.add_argument("--pi-bin", default=None, help="Path to the pi executable")
    parser.add_argument("--open", action="store_true", help="Open a browser after start")
    parser.add_argument("--no-tailscale", action="store_true", help="Do not bind the Tailscale address")
    return parser.parse_args(argv)


def main(argv=None):
    global CONFIG_PATH, CLI_ARGS, BOUND_HOSTS, BOUND_PORT
    args = parse_args(argv)
    CLI_ARGS = args
    config_path = Path(args.config) if args.config else ROOT / "config.json"
    CONFIG_PATH = config_path if config_path.is_file() or args.config else None
    cfg = load_config(config_path if (args.config or config_path.is_file()) else None, args)
    if args.no_tailscale:
        cfg["tailscale"] = False
    init_app(cfg, start_background=True, start_scheduler=True)
    threading.Thread(target=refresh_image_support, daemon=True).start()

    def _terminate(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminate)
    host = cfg["host"]
    port = cfg["port"]
    ts_ip = tailscale_ip() if cfg.get("tailscale") else None
    if ts_ip and not port_free(ts_ip, 0):
        log("Tailscale address %s is not usable; binding only %s." % (ts_ip, host))
        ts_ip = None
    server = None
    ts_server = None
    chosen = None
    for candidate in range(port, port + 20):
        if not port_free(host, candidate) or (ts_ip and not port_free(ts_ip, candidate)):
            continue
        try:
            server = PiBotServer((host, candidate), Handler)
        except OSError:
            continue
        if ts_ip:
            try:
                ts_server = PiBotServer((ts_ip, candidate), Handler)
            except OSError as exc:
                log("Tailscale address %s is not usable (%s); binding only %s." % (ts_ip, exc, host))
                ts_server = None
        chosen = candidate
        break
    if server is None:
        raise SystemExit("No free port in range %s–%s" % (port, port + 19))
    BOUND_PORT = chosen
    BOUND_HOSTS = {host, "127.0.0.1", "localhost"}
    if ts_ip and ts_server is not None:
        BOUND_HOSTS.add(ts_ip)
        threading.Thread(target=ts_server.serve_forever, daemon=True).start()
    try:
        atomic_write(DATA_DIR / "pibot.pid", str(os.getpid()) + "\n")
    except Exception as exc:
        log("Could not write pid file: " + repr(exc))
    url = "http://%s:%s/" % (host if host != "0.0.0.0" else "127.0.0.1", chosen)
    log("PiToresk is running at %s" % url)
    if ts_server is not None:
        log("Tailscale: http://%s:%s/" % (ts_ip, chosen))
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if PI:
            PI._stop.set()
            PI.stop()
        server.server_close()
        if ts_server is not None:
            ts_server.shutdown()
            ts_server.server_close()
        try:
            pid_file = DATA_DIR / "pibot.pid"
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    main()
