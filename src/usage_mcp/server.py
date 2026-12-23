"""Read how much Claude, Codex and Antigravity quota is used. Never returns tokens or account ids."""

import json
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

TIMEOUT_S = 30
CLAUDE_CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

Window = dict[str, Any]


class UsageError(Exception):
    """A provider's usage could not be read. The message is safe to show."""


def _window(name: str, used_percent: float, resets_at: str | None) -> Window:
    return {"window": name, "used_percent": round(used_percent, 1), "resets_at": resets_at}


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
        if limit.get("percent") is None:
            continue
        model = ((limit.get("scope") or {}).get("model") or {}).get("display_name")
        name = f"weekly, {model} only" if model else names.get(limit["kind"], limit["kind"])
        windows.append(_window(name, limit["percent"], limit.get("resets_at")))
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


def read_claude() -> list[Window]:
    try:
        login = json.loads(CLAUDE_CREDENTIALS.read_text(encoding="utf-8"))["claudeAiOauth"]
    except FileNotFoundError:
        raise UsageError("Claude Code is not logged in") from None
    request = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Authorization": f"Bearer {login['accessToken']}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "usage-mcp/0.1.0",
        },
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=TIMEOUT_S) as response:
            return parse_claude(json.load(response))
    except urllib.error.HTTPError as error:
        hint = {
            401: "login token expired; any Claude chat refreshes it",
            429: "asked too often; wait a few minutes",
        }.get(error.code, "unexpected answer")
        raise UsageError(f"Anthropic returned HTTP {error.code}: {hint}") from None


def read_codex() -> list[Window]:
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
                return parse_codex(message["result"])
            send({"method": "initialized"})
            send({"id": 2, "method": "account/rateLimits/read"})
        raise UsageError(f"Codex closed without answering (limit {TIMEOUT_S} seconds)")
    finally:
        timer.cancel()
        _kill_tree(process)
        process.communicate(timeout=5)


def read_antigravity() -> list[Window]:
    result = subprocess.run(
        [_executable("agy"), "usage", "--json"],
        stdin=subprocess.DEVNULL,  # stdin is the MCP channel; a child must not read it
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT_S,
    )
    if result.returncode != 0:
        raise UsageError(f"'agy usage --json' failed with exit code {result.returncode}")
    return parse_antigravity(json.loads(result.stdout))


READERS: dict[str, Callable[[], list[Window]]] = {
    "claude": read_claude,
    "codex": read_codex,
    "antigravity": read_antigravity,
}


def read_provider(name: str) -> dict[str, Any]:
    """One provider failing must not hide the others, so its error goes in its own entry."""
    try:
        return {"provider": name, "limits": READERS[name]()}
    except UsageError as error:
        return {"provider": name, "error": str(error)}
    except Exception as error:  # type only: the text could contain account data
        return {"provider": name, "error": f"could not read usage ({type(error).__name__})"}


mcp = MCPServer("usage-mcp")


@mcp.tool()
def check_usage(
    provider: Literal["all", "claude", "codex", "antigravity"] = "all",
) -> dict[str, Any]:
    """Check how much AI quota is used. Call this before delegating work to a model.

    claude = Opus, Sonnet, Haiku, Fable. codex = GPT models such as Luna.
    antigravity = Gemini models such as Hydrogen.
    used_percent is how much is USED (100 = nothing left). A model stops working when any
    limit that applies to it reaches 100. Follow the user's own rules on which limits
    matter below that. An "error" entry means unknown, not free.
    """
    names = list(READERS) if provider == "all" else [provider]
    with ThreadPoolExecutor() as pool:
        providers = list(pool.map(read_provider, names))
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "providers": providers}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
