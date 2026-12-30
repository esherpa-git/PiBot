#!/usr/bin/env python3
"""Inspect PiToresk, the Pi CLI, and configured model endpoints.

Python 3.9+ standard library only. Never prints API keys.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SECRET_KEYS = {
    "apikey", "api_key", "api-key", "key", "token", "authorization",
    "password", "secret", "access_token", "refresh_token",
}
CONN_RE = re.compile(
    r"(?:ECONNREFUSED|connection refused|failed to connect|connect(?:ion)? error)[^\n]{0,80}?"
    r"((?:\d{1,3}\.){3}\d{1,3}|localhost|\[::1\])(?::(\d{2,5}))?",
    re.I,
)
HOSTPORT_RE = re.compile(r"((?:\d{1,3}\.){3}\d{1,3}|localhost):(\d{2,5})", re.I)


def expand_path(raw):
    text = str(raw or "").strip()
    if text == "~" or text.startswith("~/"):
        return Path.home() / text[2:] if text != "~" else Path.home()
    return Path(text) if text else Path()


def load_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "missing"
    except Exception as exc:
        return None, "unreadable: %s" % exc
    return data, None


def redact(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).lower() in SECRET_KEYS:
                out[key] = "(hidden)"
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def pi_agent_dir():
    override = os.environ.get("PI_CODING_AGENT_DIR") or os.environ.get("PI_AGENT_DIR")
    if override:
        return expand_path(override)
    return Path.home() / ".pi" / "agent"


def read_pi_settings(agent_dir=None):
    agent_dir = Path(agent_dir or pi_agent_dir())
    data, err = load_json(agent_dir / "settings.json")
    info = {
        "path": str(agent_dir / "settings.json"),
        "default_provider": "",
        "default_model": "",
        "error": err,
    }
    if not isinstance(data, dict):
        return info
    provider = data.get("defaultProvider") or data.get("default_provider") or data.get("provider") or ""
    model = data.get("defaultModel") or data.get("default_model") or data.get("model") or ""
    if isinstance(model, dict):
        provider = provider or model.get("provider") or ""
        model = model.get("id") or model.get("model") or ""
    info["default_provider"] = str(provider or "").strip()
    info["default_model"] = str(model or "").strip()
    return info


def _model_ids(block):
    ids = []
    if not isinstance(block, dict):
        return ids
    for item in block.get("models") or []:
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
        elif isinstance(item, str) and item.strip():
            ids.append(item.strip())
    overrides = block.get("modelOverrides")
    if isinstance(overrides, dict):
        for key in overrides:
            if key not in ids:
                ids.append(str(key))
    return ids


def read_pi_models(agent_dir=None):
    agent_dir = Path(agent_dir or pi_agent_dir())
    data, err = load_json(agent_dir / "models.json")
    providers = []
    if isinstance(data, dict):
        raw = data.get("providers") if isinstance(data.get("providers"), dict) else {}
        for name, block in raw.items():
            if not isinstance(block, dict):
                continue
            providers.append({
                "name": str(name),
                "base_url": str(block.get("baseUrl") or block.get("base_url") or "").rstrip("/"),
                "api": str(block.get("api") or ""),
                "models": _model_ids(block),
            })
    return {
        "path": str(agent_dir / "models.json"),
        "error": err,
        "providers": providers,
    }


def models_url(base_url):
    base = (base_url or "").rstrip("/")
    if not base:
        return ""
    if base.endswith("/models"):
        return base
    return base + "/models"


def probe_endpoint(base_url, timeout=2.5):
    url = models_url(base_url)
    result = {
        "url": url,
        "reachable": False,
        "status": None,
        "models": [],
        "error": "",
    }
    if not url:
        result["error"] = "No base URL configured."
        return result
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result["status"] = getattr(response, "status", 200)
            raw = response.read(1024 * 1024)
        result["reachable"] = 200 <= int(result["status"] or 0) < 300
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            payload = None
        result["models"] = extract_model_ids(payload)
        if not result["reachable"]:
            result["error"] = "HTTP %s" % result["status"]
    except urllib.error.HTTPError as exc:
        result["status"] = exc.code
        result["error"] = "HTTP %s" % exc.code
        # Some servers answer /models with 401 when a key is required; the host is still up.
        if exc.code in (401, 403):
            result["reachable"] = True
            result["error"] = "HTTP %s (authentication required)" % exc.code
    except Exception as exc:
        result["error"] = str(exc)
    return result


def extract_model_ids(payload):
    ids = []
    rows = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            rows = payload["data"]
        elif isinstance(payload.get("models"), list):
            rows = payload["models"]
    elif isinstance(payload, list):
        rows = payload
    for item in rows:
        if isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            if mid:
                ids.append(str(mid))
        elif isinstance(item, str) and item.strip():
            ids.append(item.strip())
    return ids


def port_free(host, port):
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def find_pi(pi_bin=""):
    configured = str(pi_bin or "").strip()
    if configured:
        path = expand_path(configured)
        if path.exists():
            return str(path)
        found = shutil.which(configured)
        return found or configured
    return shutil.which("pi") or ""


def pi_version(binary):
    if not binary:
        return ""
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=8)
    except Exception as exc:
        return "could not run --version: %s" % exc
    text = (result.stdout or result.stderr or "").strip().splitlines()
    return text[0] if text else ("exit %s" % result.returncode)


def load_pibot_config(path=None):
    cfg = {
        "host": "127.0.0.1",
        "port": 8760,
        "pi_bin": "",
        "model": "",
        "provider": "",
    }
    config_path = Path(path) if path else ROOT / "config.json"
    data, err = load_json(config_path)
    if isinstance(data, dict):
        for key in cfg:
            if data.get(key) not in (None, ""):
                cfg[key] = data[key]
        cfg["port"] = int(cfg.get("port") or 8760)
    cfg["config_path"] = str(config_path)
    cfg["config_error"] = err if err != "missing" else None
    cfg["config_exists"] = config_path.is_file()
    return cfg


def collect_status(config_path=None, agent_dir=None, timeout=2.5):
    cfg = load_pibot_config(config_path)
    settings = read_pi_settings(agent_dir)
    models = read_pi_models(agent_dir)
    binary = find_pi(cfg.get("pi_bin"))
    providers = []
    for provider in models["providers"]:
        probe = probe_endpoint(provider["base_url"], timeout=timeout) if provider["base_url"] else {
            "url": "", "reachable": False, "status": None, "models": [], "error": "No base URL configured.",
        }
        providers.append({**provider, "probe": probe})
    chosen_provider = str(cfg.get("provider") or settings.get("default_provider") or "").strip()
    chosen_model = str(cfg.get("model") or settings.get("default_model") or "").strip()
    if chosen_model and "/" in chosen_model and not cfg.get("provider"):
        chosen_provider = chosen_provider or chosen_model.split("/", 1)[0]
        chosen_model = chosen_model.split("/", 1)[1]
    default_provider = next((item for item in providers if item["name"] == chosen_provider), None)
    reachable = [item for item in providers if item["probe"].get("reachable")]
    suggestion = None
    default_ok = None
    if default_provider is not None:
        default_ok = bool(default_provider["probe"].get("reachable"))
        served = default_provider["probe"].get("models") or []
        if default_ok and chosen_model and served and chosen_model not in served:
            default_ok = False
    elif chosen_provider or chosen_model:
        default_ok = False
    if default_ok is False:
        for item in reachable:
            served = item["probe"].get("models") or item.get("models") or []
            if served:
                suggestion = {"provider": item["name"], "model": served[0], "base_url": item["base_url"]}
                break
            suggestion = {"provider": item["name"], "model": (item.get("models") or [""])[0], "base_url": item["base_url"]}
            break
    host = str(cfg.get("host") or "127.0.0.1")
    port = int(cfg.get("port") or 8760)
    return {
        "python": sys.version.split()[0],
        "python_ok": sys.version_info >= (3, 9),
        "pi_bin": binary,
        "pi_found": bool(binary and (Path(binary).exists() or shutil.which(binary))),
        "pi_version": pi_version(binary) if binary and (Path(binary).exists() or shutil.which(binary)) else "",
        "config": {
            "path": cfg["config_path"],
            "exists": cfg["config_exists"],
            "error": cfg["config_error"],
            "model": cfg.get("model") or "",
            "provider": cfg.get("provider") or "",
            "host": host,
            "port": port,
        },
        "settings": settings,
        "models_file": {"path": models["path"], "error": models["error"]},
        "providers": providers,
        "selected": {"provider": chosen_provider, "model": chosen_model, "reachable": default_ok},
        "suggestion": suggestion,
        "port_free": port_free(host if host != "0.0.0.0" else "127.0.0.1", port),
    }


def extract_endpoint(text):
    blob = str(text or "")
    match = CONN_RE.search(blob) or HOSTPORT_RE.search(blob)
    if not match:
        return ""
    host = match.group(1)
    port = match.group(2) if match.lastindex and match.lastindex >= 2 else ""
    if host and port:
        return host + ":" + port
    return host or ""


def error_hint(error_text):
    endpoint = extract_endpoint(error_text)
    if endpoint:
        return ("The model server at %s is not reachable. Start it, or set model/provider in config.json. "
                "Run ./check.sh to see available models." % endpoint)
    low = str(error_text or "").lower()
    if "not found" in low or "no such file" in low:
        return "Install the Pi CLI, or set pi_bin in config.json. Run ./check.sh to verify the install."
    return "Run ./check.sh to see which model endpoints are reachable."


def format_run_error(summary, detail="", hint=""):
    parts = [summary.strip()]
    detail = " ".join(str(detail or "").split())
    if detail and detail not in summary:
        parts.append(detail)
    hint = hint or error_hint(detail or summary)
    if hint:
        parts.append(hint)
    return "\n".join(parts)


def print_report(status):
    print("PiToresk check")
    print("Python: %s%s" % (status["python"], "" if status["python_ok"] else " (need 3.9+)"))
    if status["pi_found"]:
        print("Pi CLI: %s (%s)" % (status["pi_bin"], status["pi_version"] or "version unknown"))
    else:
        print("Pi CLI: not found. Install Pi, or set pi_bin in config.json.")
    settings = status["settings"]
    print("Pi settings: %s" % settings["path"])
    if settings.get("error") and settings["error"] != "missing":
        print("  Could not read settings: %s" % settings["error"])
    print("  Default provider: %s" % (settings.get("default_provider") or "(Pi default)"))
    print("  Default model: %s" % (settings.get("default_model") or "(Pi default)"))
    print("Pi models: %s" % status["models_file"]["path"])
    if status["models_file"].get("error") == "missing":
        print("  No models.json found.")
    elif status["models_file"].get("error"):
        print("  Could not read models.json: %s" % status["models_file"]["error"])
    if not status["providers"]:
        print("  No custom providers listed.")
    for provider in status["providers"]:
        probe = provider["probe"]
        state = "reachable" if probe.get("reachable") else "not reachable"
        print("  Provider %s" % provider["name"])
        print("    baseUrl: %s" % (provider.get("base_url") or "(none)"))
        print("    configured models: %s" % (", ".join(provider.get("models") or []) or "(none listed)"))
        print("    endpoint: %s" % state)
        if probe.get("models"):
            print("    served models: %s" % ", ".join(probe["models"]))
        if probe.get("error") and not probe.get("reachable"):
            print("    error: %s" % probe["error"])
        elif probe.get("error"):
            print("    note: %s" % probe["error"])
    selected = status["selected"]
    label = "/".join(part for part in (selected.get("provider"), selected.get("model")) if part) or "Pi default"
    if selected.get("reachable") is True:
        print("Selected model %s is reachable." % label)
    elif selected.get("reachable") is False:
        print("Selected model %s is not reachable." % label)
        suggestion = status.get("suggestion")
        if suggestion:
            print("Reachable alternative: %s / %s (%s)" % (
                suggestion.get("provider"), suggestion.get("model") or "?", suggestion.get("base_url") or ""))
        else:
            print("No reachable alternative was found. Start a model server, then run this check again.")
    port_state = "free" if status["port_free"] else "already in use"
    print("PiToresk port %s:%s is %s." % (status["config"]["host"], status["config"]["port"], port_state))


def write_config(provider, model, config_path=None, assume_yes=False):
    config_path = Path(config_path or (ROOT / "config.json"))
    example = ROOT / "config.example.json"
    if config_path.exists() and not assume_yes:
        answer = input("config.json already exists. Overwrite it? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Left config.json unchanged.")
            return False
    if config_path.exists():
        backup = config_path.with_name(config_path.name + ".bak")
        backup.write_text(config_path.read_text(encoding="utf-8"), encoding="utf-8")
        print("Backup written to %s" % backup.name)
    if config_path.exists():
        data, err = load_json(config_path)
        if not isinstance(data, dict):
            data = {}
    elif example.is_file():
        data, err = load_json(example)
        if not isinstance(data, dict):
            data = {}
    else:
        data = {}
    data["provider"] = provider or ""
    data["model"] = model or ""
    config_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print("Wrote %s with provider=%s model=%s" % (config_path.name, provider or "(empty)", model or "(empty)"))
    return True


def maybe_configure(status, assume_yes=False, interactive=True):
    suggestion = status.get("suggestion")
    selected = status["selected"]
    if selected.get("reachable") is not False and status["config"]["exists"]:
        return
    if not interactive:
        return
    if not sys.stdin.isatty() and not assume_yes:
        print("Skipping config.json setup because this is not an interactive terminal.")
        return
    reachable = []
    for provider in status["providers"]:
        if not provider["probe"].get("reachable"):
            continue
        served = provider["probe"].get("models") or provider.get("models") or []
        if served:
            for model in served:
                reachable.append((provider["name"], model))
        else:
            reachable.append((provider["name"], (provider.get("models") or [""])[0]))
    if not reachable and not suggestion:
        if not status["config"]["exists"]:
            answer = "y" if assume_yes else input("Create config.json from config.example.json? [y/N] ").strip().lower()
            if answer in ("y", "yes"):
                write_config("", "", assume_yes=True)
        return
    print("Reachable choices:")
    for index, (provider, model) in enumerate(reachable, 1):
        print("  %s) %s / %s" % (index, provider, model or "(provider default)"))
    if assume_yes:
        choice = "1"
    else:
        choice = input("Choose a model to write into config.json, or press Enter to skip: ").strip()
    if not choice:
        if not status["config"]["exists"]:
            answer = input("Create config.json from config.example.json without a model override? [y/N] ").strip().lower()
            if answer in ("y", "yes"):
                write_config("", "", assume_yes=True)
        return
    try:
        provider, model = reachable[int(choice) - 1]
    except Exception:
        print("That choice is not valid.")
        return
    write_config(provider, model, assume_yes=assume_yes or not status["config"]["exists"])


def start_blockers(status):
    issues = []
    if not status.get("python_ok"):
        issues.append("Python 3.9 or newer is required.")
    if not status.get("pi_found"):
        issues.append("The Pi CLI was not found. Install Pi, or set pi_bin in config.json.")
    if not status.get("port_free"):
        issues.append("Port %s is already in use." % status.get("config", {}).get("port"))
    selected = status.get("selected") or {}
    reachable = any((item.get("probe") or {}).get("reachable") for item in status.get("providers") or [])
    if selected.get("reachable") is False or not reachable:
        issues.append("No reachable model was found. Start a model server, or set model/provider in config.json.")
    elif selected.get("reachable") is not True:
        issues.append("The configured model is not confirmed reachable.")
    return issues


def server_url(status):
    host = str((status.get("config") or {}).get("host") or "127.0.0.1")
    if host == "0.0.0.0":
        host = "127.0.0.1"
    return "http://%s:%s/" % (host, (status.get("config") or {}).get("port") or 8760)


def start_server(status):
    url = server_url(status)
    print("Starting PiToresk at %s" % url)
    print("Press Ctrl+C to stop.")
    cmd = [
        sys.executable, str(ROOT / "server.py"),
        "--host", str(status["config"].get("host") or "127.0.0.1"),
        "--port", str(status["config"].get("port") or 8760),
    ]
    config_path = status["config"].get("path")
    if config_path and Path(config_path).is_file():
        cmd += ["--config", str(config_path)]
    os.execv(sys.executable, cmd)


def offer_start(status, start=False, no_start=False, interactive=None):
    blockers = start_blockers(status)
    if blockers:
        print("PiToresk was not started. Fix the following first:")
        for item in blockers:
            print("  - " + item)
        return False
    if no_start:
        return False
    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if start:
        start_server(status)
        return True
    if not interactive:
        return False
    answer = input("Start PiToresk now on %s ? [Y/n] " % server_url(status)).strip().lower()
    if answer in ("", "y", "yes"):
        start_server(status)
        return True
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check PiToresk, Pi, and model endpoints")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--agent-dir", default=None, help="Pi agent directory (default ~/.pi/agent)")
    parser.add_argument("--json", action="store_true", help="Print machine-readable status")
    parser.add_argument("--yes", action="store_true", help="Accept the first reachable model without prompting")
    parser.add_argument("--no-prompt", action="store_true", help="Do not offer to write config.json")
    parser.add_argument("--start", action="store_true", help="Start PiToresk if every check passed")
    parser.add_argument("--no-start", action="store_true", help="Do not offer to start PiToresk")
    args = parser.parse_args(argv)
    status = collect_status(args.config, args.agent_dir)
    if args.json:
        print(json.dumps(redact(status), indent=2))
        if not status["python_ok"] or not status["pi_found"] or status["selected"].get("reachable") is False:
            return 1
        return 0
    print_report(status)
    maybe_configure(status, assume_yes=args.yes, interactive=not args.no_prompt)
    status = collect_status(args.config, args.agent_dir)
    offer_start(status, start=args.start, no_start=args.no_start)
    if start_blockers(status):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
