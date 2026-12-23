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

`used_percent` is how much is **used**: 100 means nothing is left. An `error` means unknown, not free. A provider that doesn't answer within about 30 seconds also returns an `error`.

## Where the numbers come from

- **Claude:** `api.anthropic.com/api/oauth/usage`, using the login Claude Code saved in `~/.claude/.credentials.json`. The token is sent only to Anthropic and never appears in the answer.
- **Codex:** `account/rateLimits/read` from `codex app-server`.
- **Antigravity:** `agy usage --json`.

## Limits

- Not affiliated with Anthropic, OpenAI or Google. The Claude endpoint is undocumented and can change or stop working.
- Tested on Windows 11 only. The Claude reader needs the credentials file above, so it won't work where Claude Code keeps its login somewhere else.

## Tests

```
uv run pytest
```

## License

MIT
