#!/usr/bin/env python3
"""Focused stdlib tests for PiBot config, origin checks, routines, and APIs."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402
import pibot_check  # noqa: E402


FAKE_PI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

prompt = sys.stdin.read()
args = sys.argv[1:]
session_id = args[args.index("--session-id") + 1] if "--session-id" in args else ""
session_dir = Path(args[args.index("--session-dir") + 1]) if "--session-dir" in args else None
reply = "Hello from mock Pi"
if session_dir and session_id:
    session_dir.mkdir(parents=True, exist_ok=True)
    match = None
    for path in session_dir.glob("*_" + session_id + ".jsonl"):
        match = path
        break
    if match is None:
        match = session_dir / ("session_" + session_id + ".jsonl")
        match.write_text(json.dumps({"type": "session", "id": session_id, "cwd": os.getcwd()}) + "\n", encoding="utf-8")
    with match.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": {"role": "user", "content": prompt}}) + "\n")
        handle.write(json.dumps({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}) + "\n")
print(json.dumps({"type": "tool_execution_start", "toolName": "read", "args": {"path": "README.md"}}), flush=True)
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Hello"}}), flush=True)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}), flush=True)
'''


class FakeHeaders(dict):
    def get_all(self, name):
        value = self.get(name)
        if value is None:
            return None
        if isinstance(value, list):
            return value
        return [value]


class DummyHandler:
    def __init__(self, headers, port):
        self.headers = FakeHeaders(headers)
        self.server = SimpleNamespace(server_address=("127.0.0.1", port))


class PiBotTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.project = Path(self.tmp.name) / "project"
        self.project.mkdir()
        self.pi_bin = Path(self.tmp.name) / "pi"
        self.pi_bin.write_text(FAKE_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        cfg = server.default_config()
        cfg["data_dir"] = str(self.data)
        cfg["pi_bin"] = str(self.pi_bin)
        cfg["port"] = 8760
        server.init_app(cfg, start_background=False, start_scheduler=False)
        server.BOUND_HOSTS = {"127.0.0.1", "localhost"}
        server.BOUND_PORT = 8760

    def tearDown(self):
        if server.PI:
            server.PI._stop.set()
            server.PI.stop()
        self.tmp.cleanup()

    def add_project(self):
        status, answer = server.folder_add({
            "path": str(self.project),
            "title": "Demo",
            "must_exist": True,
        })
        self.assertEqual(status, 200, answer)
        return answer["key"]


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = server.load_config(path=Path("/no/such/config.json"))
        self.assertEqual(cfg["host"], "127.0.0.1")
        self.assertEqual(cfg["port"], 8760)
        self.assertFalse(cfg["tailscale"])
        self.assertEqual(cfg["model"], "")

    def test_file_and_cli_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "host": "127.0.0.1",
                "port": 9000,
                "model": "local-model",
                "provider": "ollama",
                "data_dir": str(Path(tmp) / "runtime"),
            }), encoding="utf-8")
            cli = SimpleNamespace(host="127.0.0.1", port=9001, data_dir=None, pi_bin=None)
            cfg = server.load_config(path, cli)
            self.assertEqual(cfg["port"], 9001)
            self.assertEqual(cfg["model"], "local-model")
            self.assertEqual(cfg["provider"], "ollama")
            self.assertTrue(cfg["data_dir"].endswith("runtime"))

    def test_invalid_config_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(SystemExit):
                server.load_config(path)


class OriginTests(unittest.TestCase):
    def setUp(self):
        server.BOUND_HOSTS = {"127.0.0.1", "localhost"}

    def handler(self, **headers):
        base = {
            "Content-Type": "application/json",
            "Host": "127.0.0.1:8760",
            "Origin": "http://127.0.0.1:8760",
            "Sec-Fetch-Site": "same-origin",
        }
        base.update(headers)
        return DummyHandler(base, 8760)

    def test_allows_same_origin(self):
        self.assertTrue(server.origin_ok(self.handler()))

    def test_rejects_wrong_origin(self):
        self.assertFalse(server.origin_ok(self.handler(Origin="http://evil.example:8760")))

    def test_rejects_missing_origin_without_fetch_site(self):
        handler = self.handler()
        del handler.headers["Origin"]
        handler.headers["Sec-Fetch-Site"] = ""
        self.assertFalse(server.origin_ok(handler))

    def test_rejects_non_json(self):
        self.assertFalse(server.origin_ok(self.handler(**{"Content-Type": "text/plain"})))

    def test_rejects_wrong_host(self):
        self.assertFalse(server.origin_ok(self.handler(Host="evil.example:8760")))


class RoutineTests(PiBotTestCase):
    def test_validation_defaults_to_read_only(self):
        key = self.add_project()
        clean, err = server.routine_clean({
            "label": "Nightly",
            "prompt": "Review the repo",
            "schedule": "daily",
            "time": "22:00",
            "folder": key,
        })
        self.assertIsNone(err)
        self.assertFalse(clean["allow_write"])
        self.assertEqual(clean["schedule"], "daily")
        self.assertTrue(clean["active"])

    def test_rejects_bad_time_and_unknown_folder(self):
        key = self.add_project()
        clean, err = server.routine_clean({
            "label": "Nightly",
            "prompt": "Review",
            "schedule": "daily",
            "time": "25:00",
            "folder": key,
        })
        self.assertIsNone(clean)
        self.assertIn("HH:MM", err)
        clean, err = server.routine_clean({
            "label": "Nightly",
            "prompt": "Review",
            "schedule": "weekly",
            "time": "08:30",
            "weekday": 9,
            "folder": key,
        })
        self.assertIsNone(clean)
        clean, err = server.routine_clean({
            "label": "Nightly",
            "prompt": "Review",
            "schedule": "daily",
            "time": "08:30",
            "folder": "missing",
        })
        self.assertEqual(err, "Unknown project.")

    def test_daily_and_weekly_schedule(self):
        monday = dt.datetime(2026, 12, 28, 10, 0, 0)  # Monday
        daily = {"schedule": "daily", "time": "22:00"}
        weekly = {"schedule": "weekly", "time": "09:15", "weekday": 0}
        ts = server.routine_sched_ts(daily, monday)
        self.assertEqual(dt.datetime.fromtimestamp(ts).hour, 22)
        self.assertIsNotNone(server.routine_sched_ts(weekly, monday))
        tuesday = dt.datetime(2026, 12, 29, 10, 0, 0)
        self.assertIsNone(server.routine_sched_ts(weekly, tuesday))

    def test_corrupt_routines_file_is_not_overwritten(self):
        server.ROUTINES_FILE.write_text("{not json", encoding="utf-8")
        status, answer = server.routines_api({"action": "save", "routine": {}})
        self.assertEqual(status, 500)
        self.assertIn("damaged", answer["error"])
        self.assertEqual(server.ROUTINES_FILE.read_text(encoding="utf-8"), "{not json")
        server.PI._routine_tick()
        self.assertEqual(server.ROUTINES_FILE.read_text(encoding="utf-8"), "{not json")


class ApiTests(PiBotTestCase):
    def setUp(self):
        super().setUp()
        self.httpd = server.PiBotServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        server.BOUND_PORT = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def request(self, method, path, body=None, origin=True, content_type="application/json"):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": "127.0.0.1:%s" % self.port}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type
            headers["Content-Length"] = str(len(payload))
        if origin:
            headers["Origin"] = "http://127.0.0.1:%s" % self.port
            headers["Sec-Fetch-Site"] = "same-origin"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        data = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = raw
        return response.status, data

    def wait_idle(self, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not server.PI.running():
                return
            time.sleep(0.05)
        self.fail("Pi job did not finish")

    def test_ui_and_manifest(self):
        status, body = self.request("GET", "/", origin=False)
        self.assertEqual(status, 200)
        self.assertIn(b"PiToresk", body)
        status, body = self.request("GET", "/pi.html", origin=False)
        self.assertEqual(status, 200)
        status, data = self.request("GET", "/manifest.webmanifest", origin=False)
        self.assertEqual(status, 200)
        self.assertEqual(data["name"], "PiToresk")
        self.assertEqual(data["start_url"], "/")

    def test_state_and_origin_protection(self):
        status, data = self.request("GET", "/api/state", origin=False)
        self.assertEqual(status, 200)
        self.assertIn("pi", data)
        status, data = self.request("POST", "/api/pi/folder/add", {"path": str(self.project), "title": "Demo"}, origin=False)
        self.assertEqual(status, 403)
        self.assertIn("not allowed", data["error"])

    def test_project_thread_and_prompt_flow(self):
        status, data = self.request("POST", "/api/pi/folder/add", {
            "path": str(self.project), "title": "Demo", "must_exist": True,
        })
        self.assertEqual(status, 200, data)
        key = data["key"]
        status, data = self.request("POST", "/api/pi/new", {"title": "First thread", "folder": key})
        self.assertEqual(status, 200, data)
        thread_id = data["id"]
        status, data = self.request("GET", "/api/pi/threads", origin=False)
        self.assertEqual(status, 200)
        self.assertEqual(data["threads"][0]["id"], thread_id)
        status, data = self.request("POST", "/api/pi", {
            "prompt": "Say hello", "folder": key, "write": False,
        })
        self.assertEqual(status, 202, data)
        self.wait_idle()
        snap = server.snapshot()["pi"]
        self.assertEqual(snap["job"]["result"], "ok")
        self.assertIn("Hello from mock Pi", snap["text"])
        status, data = self.request("POST", "/api/pi/thread/rename", {"id": thread_id, "title": "Renamed"})
        self.assertEqual(status, 200)
        status, data = self.request("POST", "/api/pi/thread/open", {"id": thread_id})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["title"], "Renamed")
        status, data = self.request("POST", "/api/pi/thread/history", {"id": thread_id})
        self.assertEqual(status, 200, data)
        texts = [item.get("text") for item in data.get("items") or []]
        self.assertTrue(any("Say hello" in (text or "") for text in texts))
        self.assertTrue(any("Hello from mock Pi" in (text or "") for text in texts))

    def test_routine_run_returns_202(self):
        key = self.add_project()
        status, data = self.request("POST", "/api/pi/routines", {
            "action": "save",
            "routine": {
                "label": "Review",
                "prompt": "Summarize the project",
                "schedule": "daily",
                "time": "07:00",
                "folder": key,
                "active": True,
                "allow_write": False,
            },
        })
        self.assertEqual(status, 200, data)
        routine_key = data["routine"]["key"]
        self.assertFalse(data["routine"]["allow_write"])
        status, data = self.request("POST", "/api/pi/routines", {"action": "run", "key": routine_key})
        self.assertEqual(status, 202, data)
        self.wait_idle()
        status, data = self.request("POST", "/api/pi/routines", {"action": "toggle", "key": routine_key})
        self.assertEqual(status, 200)
        self.assertFalse(data["routine"]["active"])
        status, data = self.request("POST", "/api/pi/routines", {"action": "delete", "key": routine_key})
        self.assertEqual(status, 200)

    def test_stop_endpoint(self):
        status, data = self.request("POST", "/api/pi/stop", {})
        self.assertEqual(status, 200)
        self.assertIn("stopped", data)

    def test_check_endpoint(self):
        status, data = self.request("GET", "/api/check", origin=False)
        self.assertEqual(status, 200)
        self.assertIn("providers", data)
        self.assertIn("selected", data)
        dumped = json.dumps(data)
        self.assertNotIn("apiKey", dumped)
        self.assertNotIn("secret-key", dumped)


ERROR_PI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

prompt = sys.stdin.read()
args = sys.argv[1:]
session_id = args[args.index("--session-id") + 1] if "--session-id" in args else ""
session_dir = Path(args[args.index("--session-dir") + 1]) if "--session-dir" in args else None
error = "Connection error.: connect ECONNREFUSED 127.0.0.1:8080"
if session_dir and session_id:
    session_dir.mkdir(parents=True, exist_ok=True)
    match = None
    for path in session_dir.glob("*_" + session_id + ".jsonl"):
        match = path
        break
    if match is None:
        match = session_dir / ("session_" + session_id + ".jsonl")
        match.write_text(json.dumps({"type": "session", "id": session_id, "cwd": os.getcwd()}) + "\n", encoding="utf-8")
    with match.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": {"role": "user", "content": prompt}}) + "\n")
        handle.write(json.dumps({"type": "message", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": error}}) + "\n")
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": error}}), flush=True)
'''

EMPTY_PI = r'''#!/usr/bin/env python3
import sys
sys.stdin.read()
'''

FAIL_PI = r'''#!/usr/bin/env python3
import sys
sys.stdin.read()
sys.stderr.write("model backend exploded\n")
sys.exit(2)
'''


class ErrorVisibilityTests(PiBotTestCase):
    def start_with(self, script):
        self.pi_bin.write_text(script, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        key = self.add_project()
        status, data = server.PI.request({"prompt": "Hello", "folder": key, "write": False})
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        self.assertFalse(server.PI.running())
        return server.snapshot()["pi"]

    def test_connection_error_is_visible_even_when_pi_exits_zero(self):
        snap = self.start_with(ERROR_PI)
        self.assertEqual(snap["job"]["result"], "error")
        message = snap["job"]["message"]
        self.assertIn("ECONNREFUSED 127.0.0.1:8080", message)
        self.assertIn("not reachable", message)
        self.assertIn("./check.sh", message)
        history = server.thread_history({"id": snap["session"]["id"]})[1]
        roles = [item.get("role") for item in history.get("items") or []]
        self.assertIn("error", roles)
        texts = " ".join(item.get("text") or "" for item in history.get("items") or [])
        self.assertIn("ECONNREFUSED 127.0.0.1:8080", texts)

    def test_empty_response_is_an_error(self):
        snap = self.start_with(EMPTY_PI)
        self.assertEqual(snap["job"]["result"], "error")
        self.assertIn("without an answer", snap["job"]["message"])

    def test_nonzero_exit_includes_stderr(self):
        snap = self.start_with(FAIL_PI)
        self.assertEqual(snap["job"]["result"], "error")
        self.assertIn("model backend exploded", snap["job"]["message"])

    def test_missing_pi_binary_is_reported(self):
        server.CONFIG["pi_bin"] = str(Path(self.tmp.name) / "missing-pi")
        key = self.add_project()
        status, data = server.PI.request({"prompt": "Hello", "folder": key, "write": False})
        self.assertEqual(status, 500)
        self.assertIn("Pi was not found", data["error"])
        self.assertIn("./check.sh", data["error"])


class CheckScriptTests(unittest.TestCase):
    def test_error_hint_extracts_endpoint(self):
        hint = pibot_check.error_hint("Connection error.: connect ECONNREFUSED 127.0.0.1:8080")
        self.assertIn("127.0.0.1:8080", hint)
        self.assertIn("./check.sh", hint)

    def test_models_json_hides_api_keys_and_reads_providers(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Path(tmp)
            (agent / "settings.json").write_text(json.dumps({
                "defaultProvider": "offline",
                "defaultModel": "local-a",
            }), encoding="utf-8")
            (agent / "models.json").write_text(json.dumps({
                "providers": {
                    "offline": {
                        "baseUrl": "http://127.0.0.1:9/v1",
                        "apiKey": "secret-key",
                        "models": [{"id": "local-a"}],
                    }
                }
            }), encoding="utf-8")
            models = pibot_check.read_pi_models(agent)
            self.assertEqual(models["providers"][0]["name"], "offline")
            self.assertEqual(models["providers"][0]["models"], ["local-a"])
            redacted = json.dumps(pibot_check.redact(json.loads((agent / "models.json").read_text())))
            self.assertNotIn("secret-key", redacted)
            settings = pibot_check.read_pi_settings(agent)
            self.assertEqual(settings["default_provider"], "offline")
            self.assertEqual(settings["default_model"], "local-a")

    def test_probe_and_unreachable_default_suggests_alternative(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Models(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                raw = json.dumps({"data": [{"id": "live-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Models)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        port = httpd.server_address[1]
        try:
            probe = pibot_check.probe_endpoint("http://127.0.0.1:%s/v1" % port, timeout=2)
            self.assertTrue(probe["reachable"])
            self.assertEqual(probe["models"], ["live-model"])
            with tempfile.TemporaryDirectory() as tmp:
                agent = Path(tmp)
                (agent / "settings.json").write_text(json.dumps({
                    "defaultProvider": "down",
                    "defaultModel": "missing",
                }), encoding="utf-8")
                (agent / "models.json").write_text(json.dumps({
                    "providers": {
                        "down": {"baseUrl": "http://127.0.0.1:9/v1", "models": [{"id": "missing"}]},
                        "up": {"baseUrl": "http://127.0.0.1:%s/v1" % port, "models": [{"id": "live-model"}]},
                    }
                }), encoding="utf-8")
                status = pibot_check.collect_status(agent_dir=agent, timeout=1)
                self.assertFalse(status["selected"]["reachable"])
                self.assertEqual(status["suggestion"]["provider"], "up")
                self.assertEqual(status["suggestion"]["model"], "live-model")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_write_config_keeps_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"model":"old"}\n', encoding="utf-8")
            pibot_check.ROOT = Path(tmp)
            # write_config uses the given path; existing file requires assume_yes to overwrite.
            wrote = pibot_check.write_config("up", "live-model", config_path=path, assume_yes=True)
            self.assertTrue(wrote)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["provider"], "up")
            self.assertEqual(data["model"], "live-model")
            self.assertTrue((Path(tmp) / "config.json.bak").is_file())

    def ready_status(self, **overrides):
        status = {
            "python_ok": True,
            "pi_found": True,
            "port_free": True,
            "config": {"host": "127.0.0.1", "port": 8760, "path": "/tmp/missing-config.json"},
            "selected": {"provider": "up", "model": "live-model", "reachable": True},
            "providers": [{"name": "up", "probe": {"reachable": True}}],
        }
        status.update(overrides)
        return status

    def test_start_offer_requires_passed_checks(self):
        self.assertEqual(pibot_check.start_blockers(self.ready_status()), [])
        blockers = pibot_check.start_blockers(self.ready_status(
            pi_found=False, port_free=False,
            selected={"reachable": False},
            providers=[{"name": "down", "probe": {"reachable": False}}],
        ))
        self.assertTrue(any("Pi CLI" in item for item in blockers))
        self.assertTrue(any("already in use" in item for item in blockers))
        self.assertTrue(any("reachable model" in item for item in blockers))

    def test_start_flags_and_noninteractive_skip(self):
        started = []
        original = pibot_check.start_server
        pibot_check.start_server = lambda status: started.append(status)
        try:
            self.assertFalse(pibot_check.offer_start(self.ready_status(), no_start=True, interactive=True))
            self.assertEqual(started, [])
            self.assertFalse(pibot_check.offer_start(self.ready_status(), interactive=False))
            self.assertEqual(started, [])
            self.assertTrue(pibot_check.offer_start(self.ready_status(), start=True, interactive=False))
            self.assertEqual(len(started), 1)
            failed = self.ready_status(selected={"reachable": False}, providers=[])
            self.assertFalse(pibot_check.offer_start(failed, start=True, interactive=True))
            self.assertEqual(len(started), 1)
        finally:
            pibot_check.start_server = original


SLOW_PI = r'''#!/usr/bin/env python3
import json, sys, time
sys.stdin.read()
time.sleep(1.2)
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ToDo finished"}]}}), flush=True)
'''


class TodoTests(PiBotTestCase):
    def test_todo_store_roundtrip_and_mode(self):
        key = self.add_project()
        status, data = server.todos_api({"action": "add", "folder": key, "title": "Check logs", "text": "Review the logs"})
        self.assertEqual(status, 200, data)
        todo_key = data["todo"]["key"]
        self.assertEqual(server.TODOS_FILE.stat().st_mode & 0o777, 0o600)
        status, data = server.todos_api({"action": "rename", "key": todo_key, "title": "Review logs"})
        self.assertEqual(status, 200, data)
        stored = server.load_todos()
        self.assertEqual(stored[0]["title"], "Review logs")
        self.assertEqual(stored[0]["status"], "open")
        server.TODOS_FILE.write_text("{bad", encoding="utf-8")
        status, data = server.todos_api({"action": "add", "folder": key, "text": "Nope"})
        self.assertEqual(status, 500)
        self.assertEqual(server.TODOS_FILE.read_text(encoding="utf-8"), "{bad")

    def test_failed_todo_run_stays_open(self):
        key = self.add_project()
        status, data = server.todos_api({"action": "add", "folder": key, "title": "Broken", "text": "Do the thing"})
        self.assertEqual(status, 200, data)
        todo_key = data["todo"]["key"]
        self.pi_bin.write_text(ERROR_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        status, data = server.PI.todo_run(todo_key, False)
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        self.assertFalse(server.PI.running())
        snap = server.snapshot()["pi"]
        self.assertEqual(snap["job"]["result"], "error")
        self.assertIn("remains open", snap["job"]["message"])
        self.assertEqual(server.find_todo(todo_key)["status"], "open")

    def test_todo_run_does_not_start_twice(self):
        key = self.add_project()
        status, data = server.todos_api({"action": "add", "folder": key, "title": "Once", "text": "Run once"})
        todo_key = data["todo"]["key"]
        self.pi_bin.write_text(SLOW_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        results = []

        def run():
            results.append(server.PI.todo_run(todo_key, False))

        first = threading.Thread(target=run)
        second = threading.Thread(target=run)
        first.start()
        second.start()
        first.join()
        second.join()
        codes = sorted(item[0] for item in results)
        self.assertEqual(codes, [202, 409])
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        self.assertEqual(server.find_todo(todo_key)["status"], "done")


class UnreadTests(PiBotTestCase):
    def test_mark_clear_delete_and_orphans(self):
        folder = self.add_project()
        server.mark_unread(folder, "pibot-aaaaaaaaaaaaaaaa")
        server.mark_unread(folder, "pibot-bbbbbbbbbbbbbbbb")
        self.assertEqual(server.load_unread()[folder], ["pibot-aaaaaaaaaaaaaaaa", "pibot-bbbbbbbbbbbbbbbb"])
        server.clear_unread("pibot-aaaaaaaaaaaaaaaa", folder)
        self.assertEqual(server.load_unread()[folder], ["pibot-bbbbbbbbbbbbbbbb"])
        server.clear_unread("pibot-bbbbbbbbbbbbbbbb", folder)
        self.assertEqual(server.load_unread(), {})

        status, data = server.PI.new_conversation({"title": "Unread thread", "folder": folder})
        self.assertEqual(status, 200, data)
        tid = data["id"]
        server.mark_unread(folder, tid)
        status, data = server.thread_open({"id": tid})
        self.assertEqual(status, 200, data)
        self.assertNotIn(tid, server.load_unread().get(folder) or [])

        server.mark_unread(folder, tid)
        status, data = server.thread_delete({"id": tid})
        self.assertEqual(status, 200, data)
        self.assertEqual(server.load_unread(), {})

        server.UNREAD_FILE.write_text("{bad", encoding="utf-8")
        self.assertEqual(server.load_unread(), {})
        server.mark_unread(folder, "pibot-cccccccccccccccc")
        server.PI.session = {"id": "pibot-dddddddddddddddd", "folder": folder, "turns": 0}
        visible = server.unread_for_state("pibot-dddddddddddddddd")
        self.assertEqual(visible, {})
        server.mark_unread(folder, "pibot-dddddddddddddddd")
        visible = server.unread_for_state("pibot-dddddddddddddddd")
        self.assertEqual(visible.get(folder), ["pibot-dddddddddddddddd"])

    def test_successful_job_marks_unread_and_failed_job_does_not(self):
        folder = self.add_project()
        status, data = server.PI.request({"prompt": "Say hello", "folder": folder, "write": False})
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        snap = server.snapshot()["pi"]
        self.assertEqual(snap["job"]["result"], "ok")
        tid = snap["job"]["session"]
        self.assertIn(tid, snap["unread"].get(folder) or [])

        server.PI.new_conversation({"title": "Fail thread", "folder": folder})
        self.pi_bin.write_text(ERROR_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        status, data = server.PI.request({"prompt": "Fail please", "folder": folder, "write": False})
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        snap = server.snapshot()["pi"]
        self.assertEqual(snap["job"]["result"], "error")
        self.assertNotIn(snap["job"]["session"], (snap.get("unread") or {}).get(folder) or [])


class ScheduledTodoTests(PiBotTestCase):
    def add_todo(self):
        folder = self.add_project()
        status, data = server.todos_api({"action": "add", "folder": folder, "title": "Later", "text": "Do it later"})
        self.assertEqual(status, 200, data)
        return data["todo"]["key"]

    def future_due(self):
        when = dt.datetime.now() + dt.timedelta(hours=2)
        return when.strftime("%Y-%m-%dT%H:%M")

    def test_plan_and_reject_past_or_bad_write_flag(self):
        key = self.add_todo()
        due = self.future_due()
        status, data = server.todos_api({"action": "plan", "key": key, "due": due, "allow_write": False})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["todo"]["due"], due)
        self.assertFalse(data["todo"]["allow_write"])
        status, data = server.todos_api({"action": "plan", "key": key, "due": "2000-01-01T10:00"})
        self.assertEqual(status, 400)
        self.assertIn("past", data["error"])
        status, data = server.todos_api({"action": "plan", "key": key, "due": "tomorrow"})
        self.assertEqual(status, 400)
        status, data = server.todos_api({"action": "plan", "key": key, "due": due, "allow_write": "yes"})
        self.assertEqual(status, 400)

    def test_due_time_is_consumed_and_not_retried_after_failure(self):
        key = self.add_todo()
        status, data = server.todos_api({"action": "plan", "key": key, "due": self.future_due(), "allow_write": False})
        self.assertEqual(status, 200, data)
        todos = server.load_todos()
        todos[0]["due"] = "2000-01-01T00:00"
        server.save_todos(todos)
        self.pi_bin.write_text(ERROR_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        server.PI._todo_fire(key)
        stored = server.find_todo(key)
        self.assertTrue(stored.get("consumed"))
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        stored = server.find_todo(key)
        self.assertEqual(stored.get("status"), "open")
        self.assertTrue(stored.get("last_error"))
        server.PI._todo_tick()
        self.assertFalse(server.PI.running())
        self.assertTrue(server.find_todo(key).get("consumed"))

    def test_remove_schedule(self):
        key = self.add_todo()
        status, data = server.todos_api({"action": "plan", "key": key, "due": self.future_due(), "allow_write": True})
        self.assertEqual(status, 200, data)
        status, data = server.todos_api({"action": "plan", "key": key, "due": ""})
        self.assertEqual(status, 200, data)
        stored = server.find_todo(key)
        self.assertNotIn("due", stored)
        self.assertNotIn("allow_write", stored)


TINY_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

RPC_PI = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path
line = sys.stdin.readline()
args = sys.argv[1:]
session_id = args[args.index("--session-id") + 1] if "--session-id" in args else ""
session_dir = Path(args[args.index("--session-dir") + 1]) if "--session-dir" in args else None
reply = "saw image"
if session_dir and session_id:
    session_dir.mkdir(parents=True, exist_ok=True)
    match = session_dir / ("session_" + session_id + ".jsonl")
    match.write_text(json.dumps({"type": "session", "id": session_id}) + "\n", encoding="utf-8")
    with match.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": {"role": "user", "content": "image"}}) + "\n")
        handle.write(json.dumps({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}) + "\n")
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}), flush=True)
print(json.dumps({"type": "agent_settled"}), flush=True)
'''

SESSION_ERROR_PI = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
args = sys.argv[1:]
session_id = args[args.index("--session-id") + 1] if "--session-id" in args else ""
session_dir = Path(args[args.index("--session-dir") + 1]) if "--session-dir" in args else None
if session_dir and session_id:
    session_dir.mkdir(parents=True, exist_ok=True)
    match = session_dir / ("session_" + session_id + ".jsonl")
    match.write_text(json.dumps({"type": "session", "id": session_id, "cwd": os.getcwd()}) + "\n", encoding="utf-8")
    with match.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": {"role": "user", "content": prompt}}) + "\n")
        handle.write(json.dumps({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "partial"}], "errorMessage": "backend refused the request"}}) + "\n")
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "partial"}}), flush=True)
'''


class FeatureTests(PiBotTestCase):
    def setUp(self):
        super().setUp()
        self.agent = Path(self.tmp.name) / "agent"
        self.agent.mkdir()
        self.old_agent = server.PI_AGENT_DIR
        server.PI_AGENT_DIR = self.agent
        server.PI_IMAGE_CHECK_CACHE.clear()
        server.CONFIG["model"] = "demo-model"
        server.CONFIG["provider"] = "local"

    def tearDown(self):
        server.PI_AGENT_DIR = self.old_agent
        server.PI_IMAGE_CHECK_CACHE.clear()
        super().tearDown()

    def write_models(self, inputs, base_url="http://127.0.0.1:9"):
        payload = {
            "providers": {
                "local": {
                    "baseUrl": base_url,
                    "models": [{"id": "demo-model", "input": list(inputs)}],
                }
            }
        }
        path = self.agent / "models.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_choice_prompt_is_passed_to_pi(self):
        args = server.pi_command("session-1", False)
        self.assertIn("--append-system-prompt", args)
        prompt = args[args.index("--append-system-prompt") + 1]
        self.assertIn("```choices", prompt)
        self.assertIn("2 to 4 short options", prompt)

    def test_reported_image_support_reads_common_fields(self):
        self.assertTrue(server.reported_image_support({"architecture": {"input_modalities": ["text", "image"]}}))
        self.assertFalse(server.reported_image_support({"input_modalities": ["text"]}))
        self.assertTrue(server.reported_image_support({"capabilities": ["vision"]}))
        self.assertTrue(server.reported_image_support({"capabilities": {"vision": True}}))
        self.assertFalse(server.reported_image_support({"capabilities": {"vision": False}}))
        self.assertTrue(server.reported_image_support({"modalities": {"input": ["text", "image"]}}))
        self.assertIsNone(server.reported_image_support({"id": "demo-model"}))

    def test_live_image_check_adds_image_and_keeps_backup(self):
        path = self.write_models(["text"], base_url="http://127.0.0.1:9/v1")
        original = path.read_text(encoding="utf-8")

        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return json.dumps({"data": [{"id": "demo-model", "architecture": {"input_modalities": ["text", "image"]}}]}).encode()

        def fake_urlopen(request, timeout=3):
            self.assertEqual(timeout, 3)
            self.assertTrue(request.full_url.endswith("/v1/models"))
            return FakeResponse()

        old = server.urlopen
        server.urlopen = fake_urlopen
        try:
            self.assertTrue(server.live_image_support("local/demo-model", refresh=True))
        finally:
            server.urlopen = old
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["local"]["models"][0]["input"], ["text", "image"])
        backup = self.agent / "models.json.bak"
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        path.write_text(json.dumps({
            "providers": {"local": {"baseUrl": "http://127.0.0.1:9/v1", "models": [{"id": "demo-model", "input": ["text", "image", "audio"]}]}}
        }), encoding="utf-8")
        server.urlopen = fake_urlopen
        try:
            server.live_image_support("local/demo-model", refresh=True)
        finally:
            server.urlopen = old
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(saved["providers"]["local"]["models"][0]["input"], ["text", "image", "audio"])
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_text_only_model_refuses_images(self):
        self.write_models(["text"])
        key = self.add_project()

        def fake_live(model, refresh=False):
            return False

        old = server.live_image_support
        server.live_image_support = fake_live
        try:
            status, data = server.PI.request({
                "prompt": "Look",
                "folder": key,
                "write": False,
                "images": [{"mimeType": "image/png", "data": TINY_PNG}],
            })
        finally:
            server.live_image_support = old
        self.assertEqual(status, 409)
        self.assertIn("does not accept images", data["error"])

    def test_unreachable_provider_falls_back_to_models_json(self):
        self.write_models(["text"])
        self.assertIsNone(server.live_image_support("local/demo-model", refresh=True))
        self.assertFalse(server.model_supports_image("local/demo-model"))
        key = self.add_project()
        status, data = server.PI.request({
            "prompt": "Look",
            "folder": key,
            "write": False,
            "images": [{"mimeType": "image/png", "data": TINY_PNG}],
        })
        self.assertEqual(status, 409)
        self.assertIn("does not accept images", data["error"])

    def test_resize_uses_sips_and_falls_back_without_it(self):
        image = {"type": "image", "mimeType": "image/png", "data": TINY_PNG}
        old_bin = server.sips_bin
        server.sips_bin = lambda: ""
        try:
            self.assertEqual(server.resize_image(image), image)
        finally:
            server.sips_bin = old_bin

        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if "-g" in cmd:
                path = cmd[-1]
                if "output" in path:
                    text = "pixelWidth: 800\npixelHeight: 800\n"
                else:
                    text = "pixelWidth: 2000\npixelHeight: 2000\n"
                return type("R", (), {"stdout": text, "returncode": 0})()
            Path(cmd[-1]).write_bytes(b"small-image")
            return type("R", (), {"stdout": "", "returncode": 0})()

        old_run = server.subprocess.run
        server.sips_bin = lambda: "sips"
        server.subprocess.run = fake_run
        try:
            resized = server.resize_image(image)
        finally:
            server.subprocess.run = old_run
            server.sips_bin = old_bin
        self.assertNotEqual(resized["data"], TINY_PNG)
        self.assertTrue(any("--resampleHeightWidth" in call for call in calls))
        self.assertTrue(any(call[0] == "sips" for call in calls))

    def test_image_job_survives_missing_sips(self):
        self.write_models(["text", "image"])
        self.pi_bin.write_text(RPC_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        key = self.add_project()
        old_live = server.live_image_support
        old_bin = server.sips_bin
        server.live_image_support = lambda model, refresh=False: True
        server.sips_bin = lambda: ""
        try:
            status, data = server.PI.request({
                "prompt": "Look",
                "folder": key,
                "write": False,
                "images": [{"mimeType": "image/png", "data": TINY_PNG}],
            })
            self.assertEqual(status, 202, data)
            deadline = time.time() + 5
            while time.time() < deadline and server.PI.running():
                time.sleep(0.05)
            self.assertFalse(server.PI.running())
            self.assertEqual(server.snapshot()["pi"]["job"]["result"], "ok")
        finally:
            server.live_image_support = old_live
            server.sips_bin = old_bin

    def test_last_assistant_error_message_fails_the_job(self):
        self.pi_bin.write_text(SESSION_ERROR_PI, encoding="utf-8")
        self.pi_bin.chmod(0o755)
        key = self.add_project()
        status, data = server.PI.request({"prompt": "Hello", "folder": key, "write": False})
        self.assertEqual(status, 202, data)
        deadline = time.time() + 5
        while time.time() < deadline and server.PI.running():
            time.sleep(0.05)
        snap = server.snapshot()["pi"]
        self.assertEqual(snap["job"]["result"], "error")
        self.assertIn("backend refused the request", snap["job"]["message"])
        history = server.thread_history({"id": snap["session"]["id"]})[1]
        texts = " ".join(item.get("text") or "" for item in history.get("items") or [])
        self.assertIn("backend refused the request", texts)
        self.assertNotIn(snap["job"]["session"], (snap.get("unread") or {}).get(key) or [])

    def test_earlier_session_error_does_not_fail_a_later_answer(self):
        thread_id = "pibot-" + ("a" * 16)
        session = server.SESSION_DIR / ("session_" + thread_id + ".jsonl")
        server.SESSION_DIR.mkdir(parents=True, exist_ok=True)
        session.write_text("\n".join([
            json.dumps({"type": "message", "message": {"role": "user", "content": "one"}}),
            json.dumps({"type": "message", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "old failure"}}),
            json.dumps({"type": "message", "message": {"role": "user", "content": "two"}}),
            json.dumps({"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}),
        ]) + "\n", encoding="utf-8")
        self.assertEqual(server.latest_session_error(thread_id), "")


class FolderBrowseTests(PiBotTestCase):
    def setUp(self):
        super().setUp()
        self.httpd = server.PiBotServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        server.BOUND_PORT = self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def request(self, method, path, body=None, origin=True, content_type="application/json"):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": "127.0.0.1:%s" % self.port}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = content_type
            headers["Content-Length"] = str(len(payload))
        if origin:
            headers["Origin"] = "http://127.0.0.1:%s" % self.port
            headers["Sec-Fetch-Site"] = "same-origin"
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        data = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = raw
        return response.status, data

    def test_browse_lists_only_visible_directories(self):
        root = Path(self.tmp.name) / "browse"
        root.mkdir()
        (root / "notes").mkdir()
        (root / ".hidden").mkdir()
        (root / "readme.txt").write_text("no", encoding="utf-8")
        status, data = self.request("GET", "/api/pi/folder/browse?path=" + str(root), origin=False)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["dirs"], ["notes"])
        self.assertEqual(data["path"], str(root))
        self.assertTrue(data["parent"])

    def test_browse_permission_error_is_graceful(self):
        root = Path(self.tmp.name) / "locked"
        root.mkdir()
        os.chmod(root, 0)
        try:
            status, data = self.request("GET", "/api/pi/folder/browse?path=" + str(root), origin=False)
        finally:
            os.chmod(root, 0o755)
        self.assertEqual(status, 403)
        self.assertIn("permission", data["error"].lower())
        self.assertEqual(data["path"], str(root))

    def test_browse_rejects_foreign_host(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/pi/folder/browse", headers={"Host": "evil.example:9"})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        self.assertEqual(response.status, 403)
        self.assertIn(b"not allowed", raw)

    def test_create_folder_validation_and_success(self):
        parent = Path(self.tmp.name) / "create-parent"
        parent.mkdir()
        status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent), "name": "  fresh  "})
        self.assertEqual(status, 200, data)
        self.assertTrue((parent / "fresh").is_dir())
        status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent), "name": "fresh"})
        self.assertEqual(status, 409)
        for name in ("", "   ", ".", "..", "a/b", "a\\b"):
            status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent), "name": name})
            self.assertEqual(status, 400, name)
        status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent), "name": "x" * 256})
        self.assertEqual(status, 400)
        status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent / "missing"), "name": "child"})
        self.assertEqual(status, 404)
        self.assertFalse((parent / "missing").exists())
        status, data = self.request("POST", "/api/pi/folder/create", {"path": str(parent), "name": "nope"}, origin=False)
        self.assertEqual(status, 403)

    def test_thinking_setting_is_saved(self):
        status, data = self.request("POST", "/api/pi/thinking", {"level": "on"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["level"], "low")
        status, data = self.request("GET", "/api/pi/thinking", origin=False)
        self.assertEqual(status, 200)
        self.assertEqual(data["level"], "low")
        args = server.pi_command("pibot-" + ("b" * 16), False)
        self.assertIn("--thinking", args)
        self.assertEqual(args[args.index("--thinking") + 1], "low")


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def do_GET(self):
        if self.path.split("?", 1)[0] != "/api/state":
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({
            "pi": {
                "running": False,
                "model_label": "stub-model",
                "queue": [],
                "session": {"id": "pibot-" + ("c" * 16), "folder": "proj", "folder_label": "Notes"},
                "thinking": "",
                "folders": [],
            }
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CliTests(unittest.TestCase):
    def test_parser_accepts_job_flags_and_json(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pibot_cli", ROOT / "pibot-cli.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        args = module.build_parser().parse_args([
            "job", "Review", "--project", "Notes", "--new", "--thinking", "off",
            "--wait", "--timeout", "12", "--json",
        ])
        self.assertEqual(args.cmd, "job")
        self.assertTrue(args.new)
        self.assertEqual(args.thinking, "off")
        self.assertTrue(args.wait)
        self.assertEqual(args.timeout, 12)
        self.assertTrue(args.json)

    def test_status_json_against_stub_server(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            env = os.environ.copy()
            env["PIBOT_URL"] = "http://127.0.0.1:%s" % httpd.server_address[1]
            result = subprocess.run(
                [sys.executable, str(ROOT / "pibot-cli.py"), "status", "--json"],
                capture_output=True, text=True, env=env, timeout=10,
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["pi"], "ready")
        self.assertEqual(data["model"], "stub-model")
        self.assertEqual(data["project"], "Notes")


if __name__ == "__main__":
    unittest.main()
