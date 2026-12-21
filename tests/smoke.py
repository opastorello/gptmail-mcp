"""Smoke test: drive the gptmail_mcp server over stdio with the MCP client SDK."""

import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = [sys.executable, "-m", "gptmail_mcp.server"]


async def main() -> None:
    params = StdioServerParameters(command=SERVER[0], args=SERVER[1:])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            names = [t.name for t in tools.tools]
            print(f"TOOLS ({len(names)}): {', '.join(names)}")
            expected = {
                "gptmail_create_inbox", "gptmail_list_domains", "gptmail_list_messages",
                "gptmail_get_message", "gptmail_wait_for_message", "gptmail_wait_for_code",
                "gptmail_delete_message", "gptmail_clear_inbox", "gptmail_download_attachment",
            }
            missing = expected - set(names)
            assert not missing, f"missing tools: {missing}"

            def text(result) -> str:
                return "".join(c.text for c in result.content if c.type == "text")

            r = await session.call_tool("gptmail_list_domains", {"params": {"response_format": "json"}})
            assert not r.isError, text(r)
            print("LIST_DOMAINS: ok,", len(text(r)), "chars")

            r = await session.call_tool("gptmail_create_inbox", {"params": {}})
            assert not r.isError, text(r)
            address = text(r).strip()
            assert "@" in address, f"bad address: {address!r}"
            print(f"CREATE_INBOX: ok -> {address}")

            r = await session.call_tool(
                "gptmail_list_messages", {"params": {"address": address, "response_format": "json"}}
            )
            assert not r.isError, text(r)
            print("LIST_MESSAGES (empty inbox):", text(r)[:120])

            r = await session.call_tool(
                "gptmail_wait_for_code", {"params": {"address": address, "timeout": 3}}
            )
            print("WAIT_FOR_CODE (3s, expected timeout):", text(r)[:120])

            r = await session.call_tool("gptmail_clear_inbox", {"params": {"address": address}})
            assert not r.isError, text(r)
            print("CLEAR_INBOX:", text(r))

    print("SMOKE_OK")


asyncio.run(main())