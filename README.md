# usage-mcp

Local MCP server with one tool, `check_usage`, that tells AI agents how much Claude, Codex and Antigravity quota is used.

- **Claude:** `api.anthropic.com/api/oauth/usage`, using the local Claude Code login. The token goes only to Anthropic.
- **Codex:** `account/rateLimits/read` from `codex app-server`.
- **Antigravity:** `agy usage --json`.

The Claude endpoint is undocumented and can change. NVIDIA is not covered.

Run the tests: `uv run pytest`
