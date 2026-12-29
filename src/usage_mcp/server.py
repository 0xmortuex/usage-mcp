"""Read how much Claude, Codex and Antigravity quota is used. Never returns tokens or account ids."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

TIMEOUT_S = 30
CLAUDE_CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
T3_CLAUDE = Path.home() / ".t3" / "caches" / "claudeAgent.json"
# Every chat runs its own server process, so Claude's last answer is shared through this folder.
CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".cache") / "usage-mcp"
CLAUDE_REUSE = timedelta(minutes=5)
CLAUDE_MAX_BLOCK = timedelta(hours=1)
CLOCK_DRIFT_S = 5

NO_SESSION_NOTE = (
    "This reading lists no 5-hour (session) limit, so only the limits listed here count."
)

Window = dict[str, Any]


class UsageError(Exception):
    """A provider's usage could not be read. The message is safe to show."""

    def __init__(self, message: str, old_reading: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.old_reading = old_reading


def _window(name: str, used_percent: float | None, resets_at: str | None) -> Window:
    used = None if used_percent is None else round(used_percent, 1)
    return {"window": name, "used_percent": used, "resets_at": resets_at}


def _require(windows: list[Window]) -> list[Window]:
    # An empty list would look like "nothing used", so treat it as a failure.
    if not windows:
        raise UsageError("the provider answered but reported no limits")
    return windows


def _executable(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise UsageError(f"'{name}' is not on PATH")
    return path


def _kill_tree(process: subprocess.Popen) -> None:
    # An npm-installed codex is a .cmd shim, and kill() alone would leave the real process running.
    try:
        if sys.platform == "win32" and process.poll() is None:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
    finally:
        process.kill()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the login token on to the redirect target; fail instead."""

    def redirect_request(self, *args: Any) -> None:
        return None


def parse_claude(body: dict[str, Any]) -> list[Window]:
    names = {"session": "5-hour", "weekly_all": "weekly, all models"}
    windows = []
    for limit in body.get("limits") or []:
        model = ((limit.get("scope") or {}).get("model") or {}).get("display_name")
        name = f"weekly, {model} only" if model else names.get(limit["kind"], limit["kind"])
        windows.append(_window(name, limit.get("percent"), limit.get("resets_at")))
    return _require(windows)


def parse_codex(result: dict[str, Any]) -> list[Window]:
    limits = result.get("rateLimitsByLimitId") or {"codex": result["rateLimits"]}
    windows = []
    for limit_id, limit in limits.items():
        for key in ("primary", "secondary"):
            if not (window := limit.get(key)):
                continue
            minutes, resets = window.get("windowDurationMins"), window.get("resetsAt")
            length = {300: "5-hour", 10080: "weekly"}.get(minutes, f"{minutes} minutes")
            resets_at = datetime.fromtimestamp(resets, timezone.utc).isoformat() if resets else None
            windows.append(_window(f"{length}, {limit_id}", window["usedPercent"], resets_at))
    return _require(windows)


def parse_antigravity(body: dict[str, Any]) -> list[Window]:
    return _require(
        [
            _window(
                f"{bucket['window']}, {group['name']}",
                (1 - bucket["remaining_fraction"]) * 100,
                bucket.get("reset_time"),
            )
            for group in body["command"]["data"]["groups"]
            for bucket in group["buckets"]
        ]
    )


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Let one process in at a time. The system drops the lock if its holder dies."""
    with path.open("a") as file:
        deadline = time.monotonic() + TIMEOUT_S
        while True:
            try:
                if sys.platform == "win32":
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (PermissionError, BlockingIOError):
                if time.monotonic() > deadline:
                    raise UsageError("another usage check is still running") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            if sys.platform == "win32":  # closing the file also unlocks it, but maybe not at once
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def _load_claude(path: Path) -> tuple[list[Window], datetime | None, datetime | None]:
    """The saved limits, when they were read, and until when Anthropic must not be asked."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        limits = [_window(w["window"], w["used_percent"], w["resets_at"]) for w in saved["limits"]]
        read_at, blocked_until = (
            datetime.fromisoformat(saved[key]).astimezone(timezone.utc) if saved[key] else None
            for key in ("read_at", "blocked_until")
        )
    except (FileNotFoundError, ValueError, KeyError, TypeError, OverflowError):  # missing or corrupt: just ask
        return [], None, None
    return limits, read_at if limits else None, blocked_until


def _save_claude(
    path: Path, limits: list[Window], read_at: datetime | None, blocked_until: datetime | None
) -> None:
    saved = {
        "limits": limits,
        "read_at": read_at and read_at.isoformat(),
        "blocked_until": blocked_until and blocked_until.isoformat(),
    }
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(saved), encoding="utf-8")
        temporary.replace(path)
    except OSError as error:
        raise UsageError(f"could not save the shared answer ({type(error).__name__})") from None


def _reading(limits: list[Window], read_at: datetime) -> dict[str, Any]:
    age = datetime.now(timezone.utc) - read_at
    names = {limit["window"] for limit in limits}
    no_session = "weekly, all models" in names and "5-hour" not in names
    return {
        "read_at": read_at.isoformat(),
        "age_seconds": round(age.total_seconds()),
        "limits": limits,
        **({"note": NO_SESSION_NOTE} if no_session else {}),
    }


def _reusable(reading: dict[str, Any]) -> bool:
    """At most 5 minutes old, not from the future, and no limit has started over since."""
    now, read_at = datetime.now(timezone.utc), datetime.fromisoformat(reading["read_at"])
    resets = [datetime.fromisoformat(w["resets_at"]) for w in reading["limits"] if w["resets_at"]]
    return (
        timedelta(seconds=-CLOCK_DRIFT_S) <= now - read_at < CLAUDE_REUSE
        and not any(read_at < reset <= now for reset in resets)
    )


def _load_t3() -> dict[str, Any] | None:
    """The Claude reading T3 Code saved, or None if it has none. The file also holds account data."""
    try:
        usage = json.loads(T3_CLAUDE.read_text(encoding="utf-8")).get("usageLimits")
        # "unavailable" means T3's own check failed; any limits next to it are incomplete.
        if not usage or usage.get("unavailable"):
            return None
        # Extra paid usage is not part of the plan's limits; Anthropic's list leaves it out too.
        windows = [w for w in usage["windows"] if w["id"] != "monthly_spend"]
        if not windows:
            return None
        names = {"five_hour": "5-hour", "seven_day": "weekly, all models"}
        limits = []
        for w in windows:
            scoped = w["id"].startswith("seven_day_")
            name = f"weekly, {w['label']} only" if scoped else names.get(w["id"], w["id"])
            resets = w.get("resetsAt")
            resets_at = (
                datetime.fromisoformat(resets).astimezone(timezone.utc).isoformat() if resets else None
            )
            limits.append(_window(name, round(w["usedPercent"], 1), resets_at))
        read_at = datetime.fromisoformat(usage["checkedAt"]).astimezone(timezone.utc)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError):
        problem = "it is not valid JSON"
    except OSError as error:
        problem = f"it could not be opened ({type(error).__name__})"
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
        problem = f"its usage limits have an unexpected format ({type(error).__name__})"
    else:
        return {"source": "T3 Code", **_reading(limits, read_at)}
    raise UsageError(f"T3 Code's saved reading (~/.t3/caches/claudeAgent.json) was skipped: {problem}")


def read_claude() -> dict[str, Any]:
    try:
        t3 = _load_t3()
    except UsageError as problem:
        try:
            answer = _read_claude_directly(None)
        except Exception as error:
            answer = _failure(error)
        return {**answer, "t3_problem": str(problem)}
    if t3 and _reusable(t3):
        return t3
    return _read_claude_directly(t3)


def _read_claude_directly(t3: dict[str, Any] | None) -> dict[str, Any]:
    """The shared answer, or a new one from Anthropic. An outdated T3 reading only serves as old_reading."""
    try:
        login = json.loads(CLAUDE_CREDENTIALS.read_text(encoding="utf-8"))["claudeAiOauth"]
    except FileNotFoundError:
        raise UsageError("Claude Code is not logged in") from None
    # One file per account. The token rotates, so it is only the key when the login has no ids.
    ids = [login.get("accountUuid"), login.get("organizationUuid")]
    account = json.dumps(ids) if ids[0] else login["accessToken"]
    path = CACHE_DIR / f"claude-{hashlib.sha256(account.encode()).hexdigest()}.json"
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    with _locked(path.with_suffix(".lock")):
        limits, read_at, blocked_until = _load_claude(path)
        now = datetime.now(timezone.utc)
        shared = read_at and _reading(limits, read_at)
        if shared and _reusable(shared):
            return shared
        # A block further ahead than the maximum means the clock was changed.
        if not (blocked_until and now < blocked_until <= now + CLAUDE_MAX_BLOCK):
            try:
                limits = _ask_claude(login["accessToken"])
            except urllib.error.HTTPError as error:
                if error.code != 429:
                    hint = {401: "login token expired; any Claude chat refreshes it"}.get(
                        error.code, "unexpected answer"
                    )
                    raise UsageError(f"Anthropic returned HTTP {error.code}: {hint}") from None
                # Users report "Retry-After: 0" while the refusals go on, so 0 counts as not sent.
                header = error.headers.get("Retry-After", "")
                seconds = int(header) if header.isdecimal() else 0
                longest = int(CLAUDE_MAX_BLOCK.total_seconds())
                wait = timedelta(seconds=min(seconds, longest)) or CLAUDE_REUSE
                _save_claude(path, limits, read_at, datetime.now(timezone.utc) + wait)
            else:
                read_at = datetime.now(timezone.utc)
                _save_claude(path, limits, read_at, None)
                return _reading(limits, read_at)
    # A reading from the future means the clock was changed.
    old = [r for r in (t3, shared) if r and r["age_seconds"] >= -CLOCK_DRIFT_S]
    raise UsageError(
        "Anthropic refused the usage check (HTTP 429: asked too often). Current usage is unknown. "
        "Do not wait or retry. If the user's rules don't cover this, ask the user for the usage meter.",
        min(old, key=lambda reading: reading["age_seconds"], default=None),
    )


def _ask_claude(token: str) -> list[Window]:
    request = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "usage-mcp/0.1.0",
        },
    )
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT_S) as response:
        return parse_claude(json.load(response))


def read_codex() -> dict[str, Any]:
    process = subprocess.Popen(
        [_executable("codex"), "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    # Reading stdout has no timeout of its own; killing the process ends the loop.
    timer = threading.Timer(TIMEOUT_S, _kill_tree, [process])
    timer.start()

    def send(message: dict[str, Any]) -> None:
        process.stdin.write(json.dumps(message) + "\n")
        process.stdin.flush()

    try:
        client = {"name": "usage-mcp", "title": "usage-mcp", "version": "0.1.0"}
        send({"id": 1, "method": "initialize", "params": {"clientInfo": client}})
        for line in process.stdout:
            message = json.loads(line)
            if message.get("id") not in (1, 2):
                continue
            if "error" in message:
                raise UsageError(f"Codex refused: {message['error'].get('message')}")
            if message["id"] == 2:
                return {"limits": parse_codex(message["result"])}
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
        raise UsageError(f"Codex closed without answering (limit {TIMEOUT_S} seconds)")
    finally:
        timer.cancel()
        _kill_tree(process)
        process.communicate(timeout=5)


def read_antigravity() -> dict[str, Any]:
    process = subprocess.Popen(
        [_executable("agy"), "usage", "--json"],
        stdin=subprocess.DEVNULL,  # stdin is the MCP channel; a child must not read it
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    try:
        output, _ = process.communicate(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _kill_tree(process)  # subprocess.run would wait for everything agy started
        process.communicate(timeout=5)
        raise UsageError(f"'agy usage --json' did not answer (limit {TIMEOUT_S} seconds)") from None
    if process.returncode != 0:
        raise UsageError(f"'agy usage --json' failed with exit code {process.returncode}")
    return {"limits": parse_antigravity(json.loads(output))}


READERS: dict[str, Callable[[], dict[str, Any]]] = {
    "claude": read_claude,
    "codex": read_codex,
    "antigravity": read_antigravity,
}


def _failure(error: Exception) -> dict[str, Any]:
    if isinstance(error, UsageError):
        old = {"old_reading": error.old_reading} if error.old_reading else {}
        return {"error": str(error), **old}
    # type only: the text could contain account data
    return {"error": f"could not read usage ({type(error).__name__})"}


def read_provider(name: str) -> dict[str, Any]:
    """One provider failing must not hide the others, so its error goes in its own entry."""
    try:
        return {"provider": name, **READERS[name]()}
    except Exception as error:
        return {"provider": name, **_failure(error)}


mcp = MCPServer("usage-mcp")


@mcp.tool()
def check_usage(
    provider: Literal["all", "claude", "codex", "antigravity"] = "all",
) -> dict[str, Any]:
    """Check how much AI quota is used. Call this before delegating work to a model.
    Ask only for the provider you need: Claude refuses when it is asked too often.

    claude = Opus, Sonnet, Haiku, Fable. codex = GPT models such as Luna.
    antigravity = Gemini models such as Hydrogen.
    used_percent is how much is USED (100 = nothing left, null = not known). A model stops working when any
    limit that applies to it reaches 100. Follow the user's own rules on which limits
    matter below that. An "error" entry means unknown, not free.
    Claude's answer can be up to 5 minutes old: see its read_at and age_seconds.
    "source": "T3 Code" means it is the reading T3 Code saved, not a new check. Its read_at is
    T3 Code's latest update of any limit, so another limit in it can be older than that.
    "t3_problem" means that saved reading was unusable; the rest of the entry still counts.
    "old_reading" next to an error is out of date: never treat it as current usage.
    "note" on Claude's entry says when the reading lists no 5-hour (session) limit, as on Claude
    Ultra. Then don't look for one, ask about one or hold work back because of one, unless the
    user says the account has one: T3 Code leaves out a limit it has no number for.
    If Claude refused the check, don't wait or retry. Follow the user's rules for that case; if
    there are none, ask the user for the usage meter.
    """
    names = list(READERS) if provider == "all" else [provider]
    with ThreadPoolExecutor() as pool:
        providers = list(pool.map(read_provider, names))
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "providers": providers}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
