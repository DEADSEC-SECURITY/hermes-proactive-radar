"""Configurable adapter for mail MCP servers the registry does not recognise.

Config shape (under the source):
    provider: generic_mcp
    mapping:
      search: {tool: search_messages, args: {q: "{query}", limit: "{max_results}"}, parser: gmail_text}
      read:   {tool: get_message, args: {id: "{message_id}"}, parser: gmail_text}
      thread: {tool: get_thread, args: {id: "{thread_id}"}, parser: text}
Argument templates are formatted with the call parameters; ``parser`` selects how the result is read.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from . import mcp_parsing as parse
from .base import MailMessage, MailProvider, ProviderError

_PARSERS = ("gmail_text", "text", "json")


def _json_message(item: dict[str, Any], *, message_id: str = "") -> MailMessage:
    """Accept both flat MCP results and Gmail-style results with nested headers."""
    headers = item.get("headers") if isinstance(item.get("headers"), dict) else {}
    headers = {str(k).lower(): v for k, v in headers.items()}
    attachments = item.get("attachments")
    names = []
    if isinstance(attachments, list):
        for attachment in attachments:
            if isinstance(attachment, dict):
                name = attachment.get("filename") or attachment.get("name")
                if isinstance(name, str) and name:
                    names.append(name)
    date = str(item.get("date") or headers.get("date") or "")
    epoch = parse.parse_date(date)
    received_ms = str(item.get("internalDate") or item.get("internal_date") or "")
    if received_ms.isdigit():
        # Gmail's `after:` search uses receipt time, which can differ substantially
        # from a sender-controlled Date header. Keep the cursor on the same clock.
        epoch = int(received_ms) / 1000
        date = date or datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    body = str(item.get("body") or item.get("text") or "")
    if not body and isinstance(item.get("html"), str):
        body = parse.html_to_text(item["html"])
    snippet = str(item.get("snippet") or " ".join(body.split())[:500])
    return MailMessage(
        id=str(message_id or item.get("id") or ""),
        thread_id=str(item.get("threadId") or item.get("thread_id") or ""),
        subject=str(item.get("subject") or headers.get("subject") or ""),
        sender=str(item.get("from") or item.get("sender") or headers.get("from") or ""),
        to=str(item.get("to") or headers.get("to") or ""),
        date=date, epoch=epoch, body=body[:20000], snippet=snippet[:500],
        truncated=len(body) > 20000 or item.get("truncated") is True,
        headers={"cc": str(item.get("cc") or headers.get("cc") or "")}, attachments=names,
        labels=[str(label) for label in (item.get("labelIds") or item.get("label_ids") or []) if isinstance(label, str)],
    )


class GenericMcpMailProvider(MailProvider):
    provider_id = "generic_mcp"

    def __init__(self, call_mcp: Callable[..., Any], server: str, mapping: dict[str, Any], *, timeout: float = 30,
                 allow_write: bool = False):
        if not isinstance(mapping, dict) or "search" not in mapping or "read" not in mapping:
            raise ValueError("generic_mcp mapping requires search and read operations")
        self.call_mcp = call_mcp
        self.server = server
        self.mapping = mapping
        self.timeout = timeout
        self.read_only = not allow_write

    def _invoke(self, operation: str, *, omit_args: tuple[str, ...] = (), **params: Any) -> tuple[Any, str]:
        spec = self.mapping.get(operation)
        if not isinstance(spec, dict) or not spec.get("tool"):
            raise ProviderError(f"operation {operation} is not mapped")
        args = {}
        for key, template in (spec.get("args") or {}).items():
            if key in omit_args:
                continue
            value = template
            if isinstance(template, str):
                try:
                    value = template.format(**params)
                except (KeyError, IndexError):
                    value = template
                if template in ("{max_results}", "{limit}") and value.isdigit():
                    value = int(value)
            args[key] = value
        parser = spec.get("parser") or "gmail_text"
        if parser not in _PARSERS:
            raise ProviderError(f"unknown parser {parser}")
        try:
            raw = self.call_mcp(self.server, spec["tool"], args, timeout=self.timeout)
        except Exception as exc:
            raise ProviderError(f"{self.server}/{spec['tool']}: {str(exc)[:200]}") from exc
        return raw, parser

    def _json_result(self, raw: Any) -> dict[str, Any] | list[Any]:
        if isinstance(raw, dict) and raw.get("truncated"):
            raise ProviderError(f"{self.server}: mail result was truncated")
        if isinstance(raw, dict) and raw.get("ok") is False:
            raise ProviderError(f"{self.server}: MCP call failed ({str(raw.get('error') or 'unknown')[:100]})")
        try:
            inner = parse.unwrap(raw)
            if isinstance(inner, str):
                inner = json.loads(inner)
        except (ValueError, TypeError) as exc:
            raise ProviderError(f"{self.server}: invalid JSON mail result") from exc
        if not isinstance(inner, (dict, list)):
            raise ProviderError(f"{self.server}: invalid JSON mail result")
        return inner

    def search(self, query: str, *, max_results: int = 20) -> list[MailMessage]:
        spec = self.mapping.get("search") or {}
        page_size = max(1, min(int(spec.get("page_size") or max_results), max(1, int(max_results))))
        raw, parser = self._invoke("search", query=query, max_results=page_size, page_token="")
        if parser == "json":
            messages: list[MailMessage] = []
            seen_tokens: set[str] = set()
            while True:
                inner = self._json_result(raw)
                if isinstance(inner, dict) and inner.get("connection_required"):
                    raise ProviderError(f"{self.server}: mail connection required")
                if isinstance(inner, dict) and "messages" not in inner and "resultSizeEstimate" not in inner:
                    raise ProviderError(f"{self.server}: mail search response has no messages field")
                items = inner if isinstance(inner, list) else (inner.get("messages") if isinstance(inner, dict) else []) or []
                if not isinstance(items, list):
                    raise ProviderError(f"{self.server}: mail search messages field is invalid")
                messages.extend(_json_message(item) for item in items if isinstance(item, dict) and item.get("id"))
                token = str((inner.get("nextPageToken") or inner.get("next_page_token") or "") if isinstance(inner, dict) else "")
                if not token:
                    break
                if len(messages) >= max_results:
                    raise ProviderError(f"{self.server}: mail search exceeds max_results; increase events_per_source_cycle")
                if "{page_token}" not in (spec.get("args") or {}).values():
                    raise ProviderError(f"{self.server}: mail search has more pages but no page_token mapping")
                if token in seen_tokens:
                    raise ProviderError(f"{self.server}: repeated mail page token")
                seen_tokens.add(token)
                raw, _ = self._invoke("search", query=query, max_results=min(page_size, max_results - len(messages)), page_token=token)
            # Some Gmail MCP servers list only IDs. Read those before triage so sender and
            # subject filters, owner-sent detection, and the time cursor see real metadata.
            for index, message in enumerate(messages):
                if not (message.subject and message.sender and message.epoch):
                    messages[index] = self.read(message.id)
            return messages
        text = parse.content_texts(raw)
        return [
            MailMessage(id=item["id"], subject=item["subject"], sender=item["from"], date=item["date"], epoch=item["epoch"])
            for item in parse.parse_search_blocks(text)
        ]

    def read(self, message_id: str) -> MailMessage:
        raw, parser = self._invoke("read", message_id=message_id)
        if parser == "json":
            # Apollo's bounded full read carries Gmail's receipt timestamp, but
            # can reject oversized or malformed MIME trees. Its plain-text read remains
            # bounded and is enough to classify that message without losing it.
            read_args = (self.mapping.get("read") or {}).get("args") or {}
            if (isinstance(raw, dict) and raw.get("ok") is False
                    and raw.get("error") in ("gmail_message_too_large", "gmail_message_invalid")
                    and read_args.get("format") == "full"):
                raw, _ = self._invoke("read", message_id=message_id, omit_args=("format",))
            inner = self._json_result(raw)
            item = inner if isinstance(inner, dict) else {}
            if not item or not (item.get("id") or message_id):
                raise ProviderError(f"{self.server}: invalid mail read response")
            if item.get("connection_required"):
                raise ProviderError(f"{self.server}: mail connection required")
            return _json_message(item, message_id=message_id)
        text = parse.content_texts(raw)
        detail = parse.parse_read_text(text)
        if not detail:
            raise ProviderError(f"unreadable message {message_id}")
        body = detail.get("body") or ""
        return MailMessage(id=message_id, thread_id=detail.get("thread_id") or "", subject=detail.get("subject") or "",
                           sender=detail.get("sender") or "", date=detail.get("date") or "", body=body[:20000],
                           to=detail.get("to") or "", headers={"cc": parse.header_field(text.split("\n\n", 1)[0], "Cc")},
                           truncated=len(body) > 20000,
                           snippet=" ".join(body.split())[:500], epoch=parse.parse_date(detail.get("date") or ""))

    def thread(self, thread_id: str, *, max_chars: int = 4000) -> str:
        if not thread_id or "thread" not in self.mapping:
            return ""
        try:
            raw, _ = self._invoke("thread", thread_id=thread_id)
            return parse.content_texts(raw)[:max_chars]
        except (ProviderError, ValueError):
            return ""

    def reply(self, message_id: str, body: str, *, reply_all: bool = False,
              attachments: list[str] | None = None) -> dict[str, Any]:
        """Stage an exact in-thread reply for the broker's browser review."""
        if self.read_only or "reply" not in self.mapping:
            raise ProviderError("this mail source has no reviewed reply action")
        if reply_all or attachments:
            raise ProviderError("this reviewed reply action supports one recipient and no attachments")
        raw, parser = self._invoke("reply", message_id=message_id, body=body)
        if parser != "json":
            raise ProviderError("reviewed reply requires a JSON MCP result")
        result = self._json_result(raw)
        if not isinstance(result, dict):
            raise ProviderError("invalid reviewed reply result")
        if result.get("connection_required"):
            raise ProviderError("mail connection required for reviewed reply")
        action_id = str(result.get("action_id") or "")
        review_url = str(result.get("review_url") or "")
        prefix = str((self.mapping.get("reply") or {}).get("review_url_prefix") or "")
        if (not re.fullmatch(r"[a-f0-9]{64}", action_id) or not prefix.startswith("https://")
                or review_url != prefix + action_id or result.get("status") != "pending"):
            raise ProviderError("mail broker did not create a reviewable reply")
        return result

    def capabilities(self) -> dict[str, bool]:
        return {"search": True, "read": True, "thread": "thread" in self.mapping,
                "draft": False, "reply": not self.read_only and "reply" in self.mapping,
                "send": False, "attach": False}
