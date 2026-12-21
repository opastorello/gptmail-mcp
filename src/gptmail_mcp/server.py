"""MCP server for GPTMail (https://mail.chatgpt.org.uk) disposable email inboxes.

Wraps the `gptmail` library, which talks to the same public web endpoints the
GPTMail site uses: no API key, no account. Create an address, wait for the
message, read the verification code.

One `GPTMail` session is kept for the lifetime of the server so the browser
verification cookie and per-mailbox tokens are reused across tool calls.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime
from enum import Enum
from typing import Optional

from gptmail import (
    AccessDenied,
    GPTMail,
    GPTMailError,
    Inbox,
    Message,
    RateLimited,
    VerificationRequired,
    WaitTimeout,
)
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

# ---------------------------------------------------------------- constants

DOWNLOAD_DIR = os.path.join(tempfile.gettempdir(), "gptmail_attachments")
BODY_PREVIEW_CHARS = 300

mcp = FastMCP("gptmail_mcp")

# ------------------------------------------------------------- shared state

_gm: GPTMail | None = None


def _client() -> GPTMail:
    """The server-wide GPTMail session (cookies and tokens cached inside)."""
    global _gm
    if _gm is None:
        _gm = GPTMail()
    return _gm


def _inbox(address: str) -> Inbox:
    return _client().inbox(address)


# ------------------------------------------------------------ error helpers

def _err(e: Exception) -> str:
    """Actionable error strings, per gptmail's exception types."""
    if isinstance(e, WaitTimeout):
        return f"Error: {e}. Raise the timeout, or check the sender/subject filters."
    if isinstance(e, RateLimited):
        hint = f" The site suggests waiting {e.retry_after:.0f}s." if e.retry_after else ""
        return f"Error: rate limited by GPTMail.{hint} Wait and retry."
    if isinstance(e, VerificationRequired):
        return (
            "Error: GPTMail asked for a browser check (Turnstile) that plain HTTP "
            f"cannot pass: {e}. Retry in a minute; if it persists the site changed."
        )
    if isinstance(e, AccessDenied):
        return f"Error: GPTMail refused the mailbox: {e}. Check the address is correct."
    if isinstance(e, GPTMailError):
        return f"Error: {e}"
    return f"Error: unexpected {type(e).__name__}: {e}"


# --------------------------------------------------------- format helpers

class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON = "json"


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _domain_dict(d) -> dict:
    return {
        "name": d.name,
        "wildcard": d.wildcard,
        "added_at": d.added_at.isoformat() if d.added_at else None,
        "mx_valid": d.mx_valid,
        "mx_records": d.mx_records,
    }


def _summary_dict(m: Message) -> dict:
    body = m.body
    return {
        "id": m.id,
        "sender": m.sender,
        "subject": m.subject,
        "received_at": _iso(m.timestamp),
        "attachment_count": m.attachment_count,
        "code": m.code,
        "preview": body[:BODY_PREVIEW_CHARS],
    }


def _full_dict(m: Message) -> dict:
    return {
        "id": m.id,
        "to": m.to,
        "sender": m.sender,
        "subject": m.subject,
        "received_at": _iso(m.timestamp),
        "code": m.code,
        "codes": m.codes,
        "links": m.links,
        "body": m.body,
        "has_html": m.has_html,
        "headers": m.headers,
        "attachments": [
            {
                "id": a.id,
                "filename": a.filename,
                "content_type": a.content_type,
                "size": a.size,
                "inline": a.inline,
            }
            for a in m.attachments
        ],
    }


def _md_summary(m: Message) -> str:
    code = f" | code: **{m.code}**" if m.code else ""
    return (
        f"- **{m.subject or '(no subject)'}** from {m.sender} "
        f"at {_iso(m.timestamp)}{code} (id: {m.id})\n"
        f"  {m.body[:BODY_PREVIEW_CHARS].replace(chr(10), ' ')}"
    )


def _md_full(m: Message) -> str:
    lines = [
        f"## {m.subject or '(no subject)'}",
        f"- **From**: {m.sender}",
        f"- **To**: {m.to}",
        f"- **Received**: {_iso(m.timestamp)}",
    ]
    if m.code:
        lines.append(f"- **Code**: {m.code}")
        if len(m.codes) > 1:
            lines.append(f"- **Other candidates**: {', '.join(m.codes[1:])}")
    if m.links:
        lines.append(f"- **Links**: {', '.join(m.links)}")
    if m.attachments:
        atts = ", ".join(f"{a.filename} ({a.size} B, id {a.id})" for a in m.attachments)
        lines.append(f"- **Attachments**: {atts}")
    lines.append("")
    lines.append(m.body)
    return "\n".join(lines)


# ------------------------------------------------------------------ tools

class CreateInboxInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    local: Optional[str] = Field(
        default=None,
        description="Local part of the address (1-64 letters, digits, dots, underscores, hyphens). "
        "Random when omitted.",
        max_length=64,
    )
    domain: Optional[str] = Field(
        default=None,
        description="Domain to use, e.g. 'rael.cc' or a subdomain of a wildcard domain. "
        "Random from the site's list when omitted. See gptmail_list_domains.",
    )


@mcp.tool(
    name="gptmail_create_inbox",
    annotations={
        "title": "Create GPTMail inbox",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def gptmail_create_inbox(params: CreateInboxInput) -> str:
    """Create a disposable GPTMail inbox and return its address.

    The site has no sign-up: anyone who knows the address can read the same
    inbox. With no arguments both parts are random. Passing local and domain
    reopens that exact address if it already exists.

    Args:
        params (CreateInboxInput):
            - local (Optional[str]): local part, random when omitted
            - domain (Optional[str]): domain, random when omitted

    Returns:
        str: the new address, e.g. "k3v9x2m1qz7p@example-domain.tld"

    Use when: you need an address to receive a confirmation email or code.
    Don't use when: you already have an address (pass it to the other tools).
    """
    try:
        box = await asyncio.to_thread(_client().create_inbox, params.local, params.domain)
        return box.address
    except Exception as e:
        return _err(e)


class ListDomainsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    refresh: bool = Field(default=False, description="Bypass the 10-minute cache and re-read the site's domain list.")
    recent_days: Optional[float] = Field(
        default=None, ge=0.1, le=365,
        description="Only return domains added in the last N days, newest first.",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format.")


@mcp.tool(
    name="gptmail_list_domains",
    annotations={
        "title": "List GPTMail domains",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_list_domains(params: ListDomainsInput) -> str:
    """List the domains GPTMail currently accepts for new inboxes.

    The list is read from the site, so new domains appear on their own.
    Use recent_days to prefer freshly added domains (they are less likely
    to have spam already in flight).

    Args:
        params (ListDomainsInput):
            - refresh (bool): force a fresh read (default False)
            - recent_days (Optional[float]): only domains added in the last N days
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: markdown list or JSON with name, wildcard, added_at, mx_valid, mx_records per domain
    """
    try:
        gm = _client()
        domains = await asyncio.to_thread(gm.new_domains, params.recent_days) if params.recent_days else await asyncio.to_thread(gm.domains, params.refresh)
        if params.response_format == ResponseFormat.JSON:
            return json.dumps({"count": len(domains), "domains": [_domain_dict(d) for d in domains]}, indent=2)
        lines = [f"# GPTMail domains ({len(domains)})", ""]
        for d in domains:
            flags = []
            if d.wildcard:
                flags.append("wildcard")
            if d.added_at:
                flags.append(f"added {d.added_at:%Y-%m-%d}")
            if d.mx_valid is False:
                flags.append("MX invalid")
            suffix = f" ({', '.join(flags)})" if flags else ""
            lines.append(f"- {d.name}{suffix}")
        return "\n".join(lines)
    except Exception as e:
        return _err(e)


class ListMessagesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address, e.g. 'john@rael.cc'.", min_length=3)
    limit: int = Field(default=20, ge=1, le=100, description="Maximum messages to return, newest first.")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format.")


@mcp.tool(
    name="gptmail_list_messages",
    annotations={
        "title": "List GPTMail messages",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_list_messages(params: ListMessagesInput) -> str:
    """List messages in a GPTMail inbox, newest first.

    Summaries only (sender, subject, time, code, body preview). Use
    gptmail_get_message for the full body, links and attachments.

    Args:
        params (ListMessagesInput):
            - address (str): the inbox address
            - limit (int): max messages, 1-100 (default 20)
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: list of message summaries with has_more when more exist
    """
    try:
        box = _inbox(params.address)
        items: list[Message] = []
        has_more = False
        it = await asyncio.to_thread(lambda: box.iter_messages())
        for m in it:
            if len(items) >= params.limit:
                has_more = True
                break
            items.append(m)
        if params.response_format == ResponseFormat.JSON:
            return json.dumps(
                {"address": params.address, "count": len(items), "has_more": has_more,
                 "messages": [_summary_dict(m) for m in items]},
                indent=2,
            )
        if not items:
            return f"No messages in {params.address}."
        lines = [f"# {params.address} — {len(items)} message(s)", ""]
        lines += [_md_summary(m) for m in items]
        if has_more:
            lines.append(f"\n_more than {params.limit} messages; raise limit or use gptmail_get_message._")
        return "\n".join(lines)
    except Exception as e:
        return _err(e)


class GetMessageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)
    message_id: str = Field(..., description="Message id as returned by gptmail_list_messages.", min_length=1)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format.")


@mcp.tool(
    name="gptmail_get_message",
    annotations={
        "title": "Read GPTMail message",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_get_message(params: GetMessageInput) -> str:
    """Read one message in full: body, links, verification-code candidates and attachments.

    Args:
        params (GetMessageInput):
            - address (str): the inbox address
            - message_id (str): id from gptmail_list_messages
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: full message; json includes body, links, codes, headers, attachments
    """
    try:
        box = _inbox(params.address)
        msg = await asyncio.to_thread(box.get, params.message_id)
        if params.response_format == ResponseFormat.JSON:
            return json.dumps(_full_dict(msg), indent=2)
        return _md_full(msg)
    except Exception as e:
        return _err(e)


class WaitForMessageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)
    timeout: float = Field(default=120.0, ge=1.0, le=600.0, description="Seconds to wait before giving up.")
    sender: Optional[str] = Field(default=None, description="Only match messages from a sender containing this substring (case-insensitive).")
    subject: Optional[str] = Field(default=None, description="Only match messages whose subject contains this substring (case-insensitive).")
    include_existing: bool = Field(default=True, description="False ignores messages already in the inbox when the call starts.")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN, description="Output format.")


@mcp.tool(
    name="gptmail_wait_for_message",
    annotations={
        "title": "Wait for GPTMail message",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def gptmail_wait_for_message(params: WaitForMessageInput) -> str:
    """Block until a message arrives in the inbox and return it in full.

    This is the tool to use right after gptmail_create_inbox when waiting for
    a confirmation email. Filters narrow by sender or subject substring.

    Args:
        params (WaitForMessageInput):
            - address (str): the inbox address
            - timeout (float): seconds to wait, 1-600 (default 120)
            - sender (Optional[str]): sender substring filter
            - subject (Optional[str]): subject substring filter
            - include_existing (bool): include messages already present (default True)
            - response_format (ResponseFormat): 'markdown' or 'json'

    Returns:
        str: the full matching message, or "Error: ..." on timeout
    """
    try:
        box = _inbox(params.address)
        msg = await asyncio.to_thread(
            box.wait_for, params.timeout,
            sender=params.sender, subject=params.subject,
            include_existing=params.include_existing,
        )
        if params.response_format == ResponseFormat.JSON:
            return json.dumps(_full_dict(msg), indent=2)
        return _md_full(msg)
    except Exception as e:
        return _err(e)


class WaitForCodeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)
    timeout: float = Field(default=120.0, ge=1.0, le=600.0, description="Seconds to wait before giving up.")
    sender: Optional[str] = Field(default=None, description="Only match messages from a sender containing this substring.")
    subject: Optional[str] = Field(default=None, description="Only match messages whose subject contains this substring.")


@mcp.tool(
    name="gptmail_wait_for_code",
    annotations={
        "title": "Wait for verification code",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def gptmail_wait_for_code(params: WaitForCodeInput) -> str:
    """Wait for a message carrying a verification code and return just the code.

    Shortcut for gptmail_wait_for_message restricted to messages whose body or
    subject contains a 4-8 digit code next to a keyword like "code"/"OTP".
    Years, phone numbers and order numbers are discarded.

    Args:
        params (WaitForCodeInput):
            - address (str): the inbox address
            - timeout (float): seconds to wait, 1-600 (default 120)
            - sender (Optional[str]): sender substring filter
            - subject (Optional[str]): subject substring filter

    Returns:
        str: the code, e.g. "482913", or "Error: ..." on timeout
    """
    try:
        box = _inbox(params.address)
        code = await asyncio.to_thread(
            box.wait_for_code, params.timeout,
            sender=params.sender, subject=params.subject,
        )
        return code
    except Exception as e:
        return _err(e)


class DeleteMessageInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)
    message_id: str = Field(..., description="Message id to delete.", min_length=1)


@mcp.tool(
    name="gptmail_delete_message",
    annotations={
        "title": "Delete GPTMail message",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_delete_message(params: DeleteMessageInput) -> str:
    """Delete one message from a GPTMail inbox.

    Args:
        params (DeleteMessageInput):
            - address (str): the inbox address
            - message_id (str): id from gptmail_list_messages

    Returns:
        str: confirmation, or "Error: ..."
    """
    try:
        box = _inbox(params.address)
        await asyncio.to_thread(box.delete, params.message_id)
        return f"Deleted message {params.message_id} from {params.address}."
    except Exception as e:
        return _err(e)


class ClearInboxInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)


@mcp.tool(
    name="gptmail_clear_inbox",
    annotations={
        "title": "Clear GPTMail inbox",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_clear_inbox(params: ClearInboxInput) -> str:
    """Delete every message in a GPTMail inbox. Returns how many were removed.

    Args:
        params (ClearInboxInput):
            - address (str): the inbox address

    Returns:
        str: confirmation with the removed count, or "Error: ..."
    """
    try:
        box = _inbox(params.address)
        n = await asyncio.to_thread(box.clear)
        return f"Cleared {params.address}: {n} message(s) removed."
    except Exception as e:
        return _err(e)


class DownloadAttachmentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    address: str = Field(..., description="Full inbox address.", min_length=3)
    message_id: str = Field(..., description="Message id that carries the attachment.", min_length=1)
    attachment_id: str = Field(..., description="Attachment id from gptmail_get_message.", min_length=1)
    save_to: Optional[str] = Field(
        default=None,
        description="Destination file path. Defaults to a file named after the attachment "
        f"under {DOWNLOAD_DIR}.",
    )


@mcp.tool(
    name="gptmail_download_attachment",
    annotations={
        "title": "Download GPTMail attachment",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def gptmail_download_attachment(params: DownloadAttachmentInput) -> str:
    """Download an attachment from a message and save it to disk.

    Args:
        params (DownloadAttachmentInput):
            - address (str): the inbox address
            - message_id (str): message carrying the attachment
            - attachment_id (str): id from gptmail_get_message
            - save_to (Optional[str]): destination path; default under the temp dir

    Returns:
        str: the saved file path and size, or "Error: ..."
    """
    try:
        box = _inbox(params.address)
        msg = await asyncio.to_thread(box.get, params.message_id)
        att = next((a for a in msg.attachments if a.id == params.attachment_id), None)
        if att is None:
            ids = ", ".join(a.id for a in msg.attachments) or "none"
            return f"Error: attachment {params.attachment_id} not on message {params.message_id}. Attachments: {ids}."
        data = await asyncio.to_thread(box.download, att)
        path = params.save_to or os.path.join(DOWNLOAD_DIR, att.filename)
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return f"Saved {len(data)} bytes to {path} ({att.filename}, {att.content_type})."
    except Exception as e:
        return _err(e)


def main() -> None:
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()