# gptmail-mcp

MCP server for [GPTMail](https://mail.chatgpt.org.uk) disposable email inboxes,
wrapping the [gptmail](https://github.com/opastorello/gptmail) Python library.
No API key and no account: the server talks to the same public web endpoints
the site uses, so an agent can create an address, wait for the message and
read the verification code.

## Tools

| Tool | What it does |
|---|---|
| `gptmail_create_inbox` | Create a disposable inbox (random or chosen local part and domain) |
| `gptmail_list_domains` | List the domains the site accepts; `recent_days` prefers freshly added ones |
| `gptmail_list_messages` | List messages in an inbox, newest first, with pagination |
| `gptmail_get_message` | Full message: body, links, code candidates, attachments |
| `gptmail_wait_for_message` | Block until a message arrives, with sender/subject filters |
| `gptmail_wait_for_code` | Block until a 4-8 digit verification code arrives, return the code |
| `gptmail_delete_message` | Delete one message |
| `gptmail_clear_inbox` | Delete every message in an inbox |
| `gptmail_download_attachment` | Save an attachment to disk and return its path |

Data tools accept `response_format: "markdown" | "json"`.

## Install

```bash
git clone https://github.com/opastorello/gptmail-mcp.git
cd gptmail-mcp
uv venv .venv
uv pip install -p .venv -e .
```

The `gptmail` library is pulled from its GitHub repo by the project
dependencies; no separate clone is needed.

## Run (stdio)

```bash
.venv/Scripts/python.exe -m gptmail_mcp.server   # Windows
.venv/bin/python -m gptmail_mcp.server           # Linux/macOS
```

## Claude Code config

Register it at user scope so every session sees it:

```bash
claude mcp add gptmail --scope user -- <path-to>/gptmail-mcp/.venv/Scripts/python.exe -m gptmail_mcp.server
```

or in `~/.claude.json`:

```json
"mcpServers": {
  "gptmail": {
    "command": "<path-to>/gptmail-mcp/.venv/Scripts/python.exe",
    "args": ["-m", "gptmail_mcp.server"]
  }
}
```

## Typical flow

1. `gptmail_create_inbox` → an address
2. use that address on the service you are signing up to
3. `gptmail_wait_for_code` → the code (or `gptmail_wait_for_message` for the
   whole email; non-numeric tokens such as 32-char hex codes live in the body,
   so read them with `gptmail_get_message`)

## Notes

- One `GPTMail` session lives for the lifetime of the server, so the browser
  verification cookie and per-mailbox tokens are reused across calls.
- `mcp` is pinned to `<2`: SDK 2.x renamed `FastMCP` to `MCPServer`.
- Tests: `.venv/Scripts/python.exe tests/smoke.py` drives the server over
  stdio and exercises create, list, wait-timeout and clear.