# usage-mcp

Local MCP server with one tool, `check_usage`, that tells AI agents how much Claude, Codex and Antigravity quota is used. An agent can check it before handing work to another model.

## Install

You need [uv](https://docs.astral.sh/uv/) and Git. Add this to your MCP client's config:

```json
{
  "mcpServers": {
    "usage-mcp": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/0xmortuex/usage-mcp", "usage-mcp"]
    }
  }
}
```

You only need the providers you use. Codex needs `codex` on your PATH, and Antigravity needs `agy`. A provider that isn't installed or logged in returns an `error`, and the others still work.

## Example answer

```json
{
  "checked_at": "2026-12-23T05:08:54+00:00",
  "providers": [
    {
      "provider": "codex",
      "limits": [
        { "window": "5-hour, codex", "used_percent": 12, "resets_at": "2026-12-23T09:15:35+00:00" }
      ]
    },
    { "provider": "antigravity", "error": "'agy' is not on PATH" }
  ]
}
```

`used_percent` is how much is **used**: 100 means nothing is left, and `null` means the provider lists the limit without a number. An `error` means unknown, not free. A provider that doesn't answer within about 30 seconds also returns an `error` (Claude can take a minute when another check is running).

Claude's entry also has `read_at` and `age_seconds`, because its last answer is reused for 5 minutes. `"source": "T3 Code"` means the numbers come from T3 Code's saved reading (see below). T3 Code can update one limit at a time but saves only one time for all of them, so a limit can be older than `read_at` says, mostly while T3 Code's own checks fail. `t3_problem` means that reading was there but unusable, and says why; the rest of the entry still counts. `note` appears when Claude reports weekly limits but no 5-hour (session) limit, as on Claude Ultra: then only the limits in the list count. T3 Code leaves out a limit it has no number for, so with `"source": "T3 Code"` the note is less certain. If Anthropic refuses a check (HTTP 429), the entry has an `error`, plus an `old_reading` if there was an earlier answer. Don't use an old reading as current usage: look at the usage meter in your app instead.

## Where the numbers come from

- **Claude, if you use [T3 Code](https://t3.codes):** the reading T3 Code saved in `~/.t3/caches/claudeAgent.json`, if it is less than 5 minutes old and no limit has reset since. This needs no login and no network. The file is only read, and only its usage limits are used. It isn't matched to your Claude Code login, so if T3 Code uses another account, or you just switched, you see that account's numbers.
- **Claude, otherwise:** `api.anthropic.com/api/oauth/usage`, using the login Claude Code saved in `~/.claude/.credentials.json`. The token is sent only to Anthropic and never appears in the answer. The endpoint refuses frequent checks, so all running copies share the last answer, or the last refusal, through a small file in `%LOCALAPPDATA%\usage-mcp` (`~/.cache/usage-mcp` on other systems). It holds only the limits and timestamps, and its name is a hash of the account (or of the login token, if the login has no account id), so another login never sees it.
- **Codex:** `account/rateLimits/read` from `codex app-server`.
- **Antigravity:** `agy usage --json`.

## Limits

- Not affiliated with Anthropic, OpenAI or Google. The Claude endpoint is undocumented and can change or stop working. Other apps on the same login may ask it too, so a check can still be refused.
- Tested on Windows 11 only. Without a recent T3 Code reading, the Claude reader needs the credentials file above, so it won't work where Claude Code keeps its login somewhere else.

## Tests

```
uv sync
uv run --no-sync pytest
```

## License

MIT
