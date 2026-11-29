"""An ID-only mail search must be hydrated before rules judge the message."""
from __future__ import annotations

import pytest

from radar.providers.base import ProviderError
from radar.providers.generic_mcp import GenericMcpMailProvider


MAPPING = {
    "search": {"tool": "gmail_search", "args": {"account": "123", "query": "{query}", "limit": "{max_results}"}, "parser": "json"},
    "read": {"tool": "gmail_get", "args": {"account": "123", "message_id": "{message_id}"}, "parser": "json"},
}


def test_id_only_search_reads_nested_headers_before_triage():
    calls = []

    def call(server, tool, args, *, timeout):
        calls.append((server, tool, args))
        if tool == "gmail_search":
            return {"ok": True, "result": {"messages": [{"id": "ab12", "threadId": "ff11"}]}}
        return {"ok": True, "result": {
            "id": "ab12", "thread_id": "ff11", "headers": {
                "from": "Friend <friend@example.test>", "to": "me@example.test", "subject": "Dinner"},
            "internal_date": "1795953600000", "text": "Please confirm dinner.", "label_ids": ["INBOX"],
        }}

    provider = GenericMcpMailProvider(call, "apollo-gmail", MAPPING)
    messages = provider.search("in:inbox", max_results=20)
    assert len(messages) == 1
    mail = messages[0]
    assert (mail.id, mail.thread_id, mail.subject, mail.sender, mail.to) == (
        "ab12", "ff11", "Dinner", "Friend <friend@example.test>", "me@example.test")
    assert mail.epoch == 1795953600 and mail.body == "Please confirm dinner."
    assert calls == [
        ("apollo-gmail", "gmail_search", {"account": "123", "query": "in:inbox", "limit": 20}),
        ("apollo-gmail", "gmail_get", {"account": "123", "message_id": "ab12"}),
    ]


def test_broker_reconnection_is_a_read_error_not_an_empty_mailbox():
    provider = GenericMcpMailProvider(
        lambda *_args, **_kwargs: {"ok": True, "result": {"connection_required": True}},
        "apollo-gmail", MAPPING)
    with pytest.raises(ProviderError, match="connection required"):
        provider.search("in:inbox")
