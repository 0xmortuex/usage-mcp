import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import pytest

from usage_mcp import server


@pytest.fixture(autouse=True)
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "CACHE_DIR", tmp_path / "cache")
    return tmp_path / "cache"


@pytest.fixture(autouse=True)
def t3_file(monkeypatch, tmp_path):
    """No test may read the real T3 Code file."""
    monkeypatch.setattr(server, "T3_CLAUDE", tmp_path / "t3.json")
    return tmp_path / "t3.json"


def save_t3(path, minutes_old, **changes):
    checked_at = datetime.now(timezone.utc) - timedelta(minutes=minutes_old)
    resets = "2026-01-01T00:00:00Z"
    windows = [
        {"id": "five_hour", "label": "Session", "usedPercent": 27, "resetsAt": resets},
        {"id": "seven_day", "label": "Weekly", "usedPercent": 40},
        {"id": "seven_day_fable", "label": "Fable", "usedPercent": 3},
    ]
    usage = {"checkedAt": checked_at.isoformat(), "windows": windows, **changes}
    path.write_text(json.dumps({"auth": {"email": "private"}, "usageLimits": usage}))


class FakeAnthropic:
    """Answers like the usage endpoint and counts how often it was asked."""

    def __init__(self, login):
        self.login, self.asked = login, 0
        self.status, self.percent, self.retry_after, self.delay = 200, 8, None, 0
        self.resets_at = "2099-01-01T00:00:00+00:00"
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fake.asked += 1
                time.sleep(fake.delay)
                self.send_response(fake.status)
                if fake.retry_after is not None:
                    self.send_header("Retry-After", fake.retry_after)
                self.end_headers()
                limits = [{"kind": "session", "percent": fake.percent, "resets_at": fake.resets_at}]
                self.wfile.write(json.dumps({"limits": limits}).encode())

            def log_message(self, *args):
                pass

        self.web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.web.server_port}/usage"
        threading.Thread(target=self.web.serve_forever, daemon=True).start()

    def log_in(self, account, token="fake-token"):
        login = {"accessToken": token, "accountUuid": account, "organizationUuid": "fake-org"}
        self.login.write_text(json.dumps({"claudeAiOauth": login}))


@pytest.fixture
def anthropic(monkeypatch, tmp_path):
    fake = FakeAnthropic(tmp_path / "login.json")
    fake.log_in("fake-account")
    monkeypatch.setattr(server, "CLAUDE_CREDENTIALS", fake.login)
    monkeypatch.setattr(server, "CLAUDE_USAGE_URL", fake.url)
    yield fake
    fake.web.shutdown()
    fake.web.server_close()


YEAR_ONE = json.dumps(
    {
        "limits": [{"window": "x", "used_percent": 1, "resets_at": None}],
        "read_at": "0001-01-01T00:00:00+14:00",
        "blocked_until": None,
    }
).encode()


def rewind(cache_dir, minutes):
    """Make everything in the shared file look older."""
    (path,) = cache_dir.glob("*.json")
    saved = json.loads(path.read_text())
    for key in ("read_at", "blocked_until"):
        if saved[key]:
            moved = datetime.fromisoformat(saved[key]) - timedelta(minutes=minutes)
            saved[key] = moved.isoformat()
    path.write_text(json.dumps(saved))


def test_two_processes_share_one_request(anthropic, cache_dir, t3_file):
    anthropic.delay = 1
    code = (
        "import json, sys; from pathlib import Path; from usage_mcp import server;"
        "server.CLAUDE_CREDENTIALS, server.CACHE_DIR = Path(sys.argv[1]), Path(sys.argv[2]);"
        "server.CLAUDE_USAGE_URL, server.T3_CLAUDE = sys.argv[3], Path(sys.argv[4]);"
        "print(json.dumps(server.read_provider('claude')))"
    )
    paths = [str(anthropic.login), str(cache_dir), anthropic.url, str(t3_file)]
    command = [sys.executable, "-c", code, *paths]
    processes = [subprocess.Popen(command, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    first, second = (json.loads(p.communicate(timeout=60)[0]) for p in processes)
    assert anthropic.asked == 1
    assert first["limits"] == second["limits"] == [
        {"window": "5-hour", "used_percent": 8, "resets_at": anthropic.resets_at}
    ]
    assert first["read_at"] == second["read_at"]


def test_claude_is_asked_again_after_five_minutes(anthropic, cache_dir):
    server.read_claude()
    rewind(cache_dir, 4)
    assert 240 <= server.read_claude()["age_seconds"] < 300
    assert anthropic.asked == 1
    rewind(cache_dir, 2)
    anthropic.percent = 50
    assert server.read_claude()["limits"][0]["used_percent"] == 50
    assert anthropic.asked == 2


@pytest.mark.parametrize("retry_after, minutes", [(None, 5), ("0", 5), ("1200", 20), ("9" * 14, 60)])
def test_refusal_is_remembered_and_old_reading_is_marked(
    anthropic, cache_dir, retry_after, minutes
):
    server.read_claude()
    rewind(cache_dir, 10)
    anthropic.status, anthropic.retry_after = 429, retry_after
    for _ in range(2):
        refused = server.read_provider("claude")
        assert "ask the user" in refused["error"]
        assert "limits" not in refused
        assert refused["old_reading"]["age_seconds"] >= 600
    assert anthropic.asked == 2
    anthropic.status = 200
    rewind(cache_dir, minutes - 1)
    assert "error" in server.read_provider("claude")
    rewind(cache_dir, 2)
    assert server.read_provider("claude")["age_seconds"] == 0
    assert anthropic.asked == 3


def test_clock_set_back_does_not_block_or_reuse(anthropic, cache_dir):
    server.read_claude()
    rewind(cache_dir, 10)
    anthropic.status = 429
    server.read_provider("claude")
    rewind(cache_dir, -60 * 24 * 30)
    anthropic.status = 200
    assert server.read_provider("claude")["age_seconds"] == 0
    assert anthropic.asked == 3


def test_failed_save_is_a_clear_error(anthropic, cache_dir, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError

    monkeypatch.setattr(server.Path, "replace", denied)
    assert "could not save the shared answer" in server.read_provider("claude")["error"]


def test_first_refusal_has_no_old_reading(anthropic):
    anthropic.status = 429
    assert set(server.read_provider("claude")) == {"provider", "error"}


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"\xff", b'{"limits": [1]}', YEAR_ONE])
def test_corrupt_shared_file_means_ask(anthropic, cache_dir, content):
    server.read_claude()
    (path,) = cache_dir.glob("*.json")
    path.write_bytes(content)
    assert server.read_claude()["limits"][0]["used_percent"] == 8
    assert anthropic.asked == 2


def test_other_account_never_sees_the_saved_numbers(anthropic, cache_dir):
    server.read_claude()
    anthropic.log_in("fake-account", token="rotated-token")
    server.read_claude()
    assert anthropic.asked == 1
    anthropic.log_in("other-account")
    anthropic.status = 429
    assert "old_reading" not in server.read_provider("claude")
    assert anthropic.asked == 2
    saved = "".join(f.name + f.read_text() for f in cache_dir.iterdir())
    assert not any(s in saved for s in ("token", "account", "fake-org"))


def test_fresh_t3_reading_needs_no_network_or_login(anthropic, t3_file):
    anthropic.login.unlink()
    save_t3(t3_file, 4)
    answer = server.read_provider("claude")
    assert answer["source"] == "T3 Code"
    assert 240 <= answer["age_seconds"] <= 300
    assert answer["limits"] == [
        {"window": "5-hour", "used_percent": 27, "resets_at": "2026-01-01T00:00:00+00:00"},
        {"window": "weekly, all models", "used_percent": 40, "resets_at": None},
        {"window": "weekly, Fable only", "used_percent": 3, "resets_at": None},
    ]
    assert "private" not in json.dumps(answer)
    assert anthropic.asked == 0


@pytest.mark.parametrize(
    "ids, noted",
    [
        (["seven_day", "seven_day_fable"], True),
        (["five_hour", "seven_day"], False),
        (["seven_day_fable"], False),
    ],
)
def test_note_only_when_there_is_no_five_hour_limit(t3_file, ids, noted):
    save_t3(t3_file, 1, windows=[{"id": i, "label": "Fable", "usedPercent": 3} for i in ids])
    assert ("note" in server.read_provider("claude")) == noted


def test_t3_reading_works_during_a_block(anthropic, t3_file):
    anthropic.status = 429
    assert "error" in server.read_provider("claude")
    save_t3(t3_file, 1)
    assert server.read_provider("claude")["limits"][0]["used_percent"] == 27
    assert anthropic.asked == 1


@pytest.mark.parametrize(
    "minutes_old, changes",
    [
        (6, {}),
        (-6, {}),
        (1, {"windows": []}),
        (1, {"windows": [{"id": "monthly_spend", "label": "Spend", "usedPercent": 100}]}),
        (1, {"unavailable": {"reason": "probeFailed"}}),
    ],
)
def test_unusable_t3_reading_means_ask(anthropic, t3_file, minutes_old, changes):
    save_t3(t3_file, minutes_old, **changes)
    answer = server.read_provider("claude")
    assert answer["limits"][0]["used_percent"] == 8
    assert not {"source", "t3_problem"} & set(answer)
    assert anthropic.asked == 1


def test_reading_is_not_reused_after_a_limit_reset(anthropic, cache_dir, t3_file):
    reset = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    full = {"id": "five_hour", "label": "Session", "usedPercent": 97, "resetsAt": reset}
    save_t3(t3_file, 2, windows=[full])
    assert server.read_claude()["limits"][0]["used_percent"] == 8
    t3_file.unlink()
    [saved] = cache_dir.glob("claude-*.json")
    data = json.loads(saved.read_text())
    data["limits"][0].update(used_percent=97, resets_at=reset)
    saved.write_text(json.dumps(data))
    rewind(cache_dir, 2)
    assert server.read_claude()["limits"][0]["used_percent"] == 8
    assert anthropic.asked == 2


def test_old_reading_is_never_from_the_future(anthropic, cache_dir, t3_file):
    server.read_claude()
    rewind(cache_dir, -30)
    save_t3(t3_file, 10)
    anthropic.status = 429
    assert server.read_provider("claude")["old_reading"]["source"] == "T3 Code"


@pytest.mark.parametrize(
    "content, reason",
    [
        ('{"usageLimits": {', "not valid JSON"),
        ("[]", "unexpected format"),
        ('{"usageLimits": {"checkedAt": 5, "windows": [{"id": "private"}]}}', "unexpected format"),
    ],
)
def test_broken_t3_file_is_reported(anthropic, t3_file, content, reason):
    t3_file.write_text(content)
    answer = server.read_provider("claude")
    assert answer["limits"][0]["used_percent"] == 8
    assert "claudeAgent.json" in answer["t3_problem"] and reason in answer["t3_problem"]
    anthropic.login.unlink()
    failed = server.read_provider("claude")
    assert "not logged in" in failed["error"] and reason in failed["t3_problem"]
    assert "private" not in json.dumps([answer, failed])


def test_old_reading_is_the_newer_of_t3_and_shared(anthropic, cache_dir, t3_file):
    server.read_claude()
    rewind(cache_dir, 20)
    anthropic.status = 429
    save_t3(t3_file, 10)
    assert server.read_provider("claude")["old_reading"]["source"] == "T3 Code"
    save_t3(t3_file, 30)
    assert "source" not in server.read_provider("claude")["old_reading"]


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


def test_limits_without_a_number_are_kept(anthropic, monkeypatch):
    body = {"limits": [{"kind": "session", "percent": None}, {"kind": "weekly_all", "percent": None}]}
    windows = server.parse_claude(body)
    assert [(w["window"], w["used_percent"]) for w in windows] == [
        ("5-hour", None),
        ("weekly, all models", None),
    ]
    monkeypatch.setattr(server, "_ask_claude", lambda token: windows)
    for _ in range(2):  # the second answer comes from the shared file
        answer = server.read_provider("claude")
        assert answer["limits"] == windows and "note" not in answer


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

    readers = {"claude": broken, "codex": lambda: {"limits": [{"window": "x"}]}}
    monkeypatch.setattr(server, "READERS", readers)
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


@pytest.mark.parametrize("provider, message", [("codex", "without answering"), ("antigravity", "did not answer")])
def test_a_program_that_never_answers_becomes_an_error(monkeypatch, tmp_path, provider, message):
    silent = tmp_path / ("silent.cmd" if sys.platform == "win32" else "silent")
    code = "import time; time.sleep(60)"
    if sys.platform == "win32":
        silent.write_text(f'@"{sys.executable}" -c "{code}"\n')
    else:
        silent.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c "{code}"\n')
        silent.chmod(0o755)
    monkeypatch.setattr(server, "TIMEOUT_S", 2)
    monkeypatch.setattr(server, "_executable", lambda name: str(silent))
    started = time.monotonic()
    assert message in server.read_provider(provider)["error"]
    assert time.monotonic() - started < 20
