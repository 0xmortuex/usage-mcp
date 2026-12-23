import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from usage_mcp import server


def test_claude_reports_used_percent_per_model():
    body = {
        "limits": [
            {"kind": "session", "percent": 8, "resets_at": "A"},
            {"kind": "weekly_scoped", "percent": 0, "scope": {"model": {"display_name": "Fable"}}},
        ]
    }
    assert server.parse_claude(body) == [
        {"window": "5-hour", "used_percent": 8, "resets_at": "A"},
        {"window": "weekly, Fable only", "used_percent": 0, "resets_at": None},
    ]


def test_codex_names_windows_and_drops_account_id():
    limit = {
        "primary": {"usedPercent": 12, "windowDurationMins": 300, "resetsAt": 0},
        "secondary": {"usedPercent": 92, "windowDurationMins": 10080, "resetsAt": 1798322157},
    }
    windows = server.parse_codex({"rateLimitsByLimitId": {"codex": limit}, "accountId": "private"})
    assert [(w["window"], w["used_percent"]) for w in windows] == [
        ("5-hour, codex", 12),
        ("weekly, codex", 92),
    ]
    assert "private" not in json.dumps(windows)


def test_antigravity_turns_remaining_into_used():
    bucket = {"window": "weekly", "remaining_fraction": 0.25, "reset_time": "B"}
    body = {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [bucket]}]}}}
    assert server.parse_antigravity(body) == [
        {"window": "weekly, Gemini Models", "used_percent": 75, "resets_at": "B"}
    ]


def test_no_limits_is_an_error_not_free_quota():
    with pytest.raises(server.UsageError):
        server.parse_claude({"limits": []})


def test_one_failure_does_not_hide_others_or_leak_text(monkeypatch):
    def broken():
        raise ValueError("secret-token")

    monkeypatch.setattr(server, "READERS", {"claude": broken, "codex": lambda: [{"window": "x"}]})
    result = server.check_usage()
    assert "secret-token" not in json.dumps(result)
    claude, codex = result["providers"]
    assert claude["error"] == "could not read usage (ValueError)"
    assert codex["limits"] == [{"window": "x"}]


def test_login_token_is_not_sent_to_a_redirect_target(monkeypatch, tmp_path):
    requested = []

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def log_message(self, *args):
            pass

    web = HTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    login = tmp_path / "credentials.json"
    login.write_text(json.dumps({"claudeAiOauth": {"accessToken": "fake"}}))
    monkeypatch.setattr(server, "CLAUDE_CREDENTIALS", login)
    monkeypatch.setattr(server, "CLAUDE_USAGE_URL", f"http://127.0.0.1:{web.server_port}/usage")
    try:
        with pytest.raises(server.UsageError, match="HTTP 302"):
            server.read_claude()
    finally:
        web.shutdown()
        web.server_close()
    assert requested == ["/usage"]


@pytest.mark.skipif(sys.platform != "win32", reason=".cmd shims are Windows only")
def test_kill_tree_stops_the_process_behind_a_cmd_shim(tmp_path):
    shim = tmp_path / "shim.cmd"
    shim.write_text(f'@"{sys.executable}" -c "print(1, flush=True); import time; time.sleep(60)"\n')
    process = subprocess.Popen([str(shim)], stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "1"
    server._kill_tree(process)
    process.communicate(timeout=10)  # hangs while the real process still holds stdout


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill is Windows only")
def test_process_is_killed_even_if_taskkill_fails(monkeypatch):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def broken(*args, **kwargs):
        raise FileNotFoundError("taskkill")

    monkeypatch.setattr(server.subprocess, "run", broken)
    with pytest.raises(FileNotFoundError):
        server._kill_tree(process)
    assert process.wait(timeout=5) != 0


def test_codex_that_never_answers_becomes_an_error(monkeypatch, tmp_path):
    silent = tmp_path / ("codex.cmd" if sys.platform == "win32" else "codex")
    code = "import time; time.sleep(60)"
    if sys.platform == "win32":
        silent.write_text(f'@"{sys.executable}" -c "{code}"\n')
    else:
        silent.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c "{code}"\n')
        silent.chmod(0o755)
    monkeypatch.setattr(server, "TIMEOUT_S", 2)
    monkeypatch.setattr(server, "_executable", lambda name: str(silent))
    started = time.monotonic()
    assert "without answering" in server.read_provider("codex")["error"]
    assert time.monotonic() - started < 20
