"""An ID-only mail search must be hydrated before rules judge the message."""
from __future__ import annotations

import json
import pytest

from radar.providers.base import ProviderError
from radar.providers.generic_mcp import GenericMcpMailProvider


MAPPING = {
    "search": {"tool": "gmail_search", "args": {"account": "123", "query": "{query}", "limit": "{max_results}", "page_token": "{page_token}"},
               "page_size": 20, "parser": "json"},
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
        ("apollo-gmail", "gmail_search", {"account": "123", "query": "in:inbox", "limit": 20, "page_token": ""}),
        ("apollo-gmail", "gmail_get", {"account": "123", "message_id": "ab12"}),
    ]


def test_native_hermes_mcp_json_string_is_ingested():
    def call(_server, tool, _args, *, timeout):
        if tool == "gmail_search":
            value = {"messages": [{"id": "ab12", "threadId": "ff11"}]}
        else:
            value = {"id": "ab12", "thread_id": "ff11", "headers": {
                "from": "Friend <friend@example.test>", "subject": "Dinner",
                "date": "Sun, 29 Nov 2026 12:00:00 +0000"}, "text": "Please confirm."}
        return {"ok": True, "result": json.dumps(value)}

    messages = GenericMcpMailProvider(call, "apollo-gmail", MAPPING).search("in:inbox")
    assert len(messages) == 1
    assert messages[0].subject == "Dinner"
    assert messages[0].body == "Please confirm."
    assert messages[0].epoch is not None


def test_gmail_receipt_time_overrides_sender_date_for_cursor():
    read = {"id": "ab12", "headers": {"date": "Sat, 28 Nov 2026 12:00:00 +0000"},
            "internalDate": "1795953600000", "text": "Please confirm."}
    provider = GenericMcpMailProvider(
        lambda *_a, **_kw: {"ok": True, "result": json.dumps(read)}, "apollo-gmail", MAPPING)
    assert provider.read("ab12").epoch == 1795953600


def test_full_format_html_only_mail_keeps_visible_text():
    read = {"id": "ab12", "headers": {"subject": "Reservation"},
            "internalDate": "1795953600000", "text": "", "html": "<p>Confirm by Friday</p>"}
    provider = GenericMcpMailProvider(
        lambda *_a, **_kw: {"ok": True, "result": json.dumps(read)}, "apollo-gmail", MAPPING)
    assert provider.read("ab12").body == "Confirm by Friday"


@pytest.mark.parametrize("code", ["gmail_message_too_large", "gmail_message_invalid"])
def test_rejected_full_read_retries_bounded_plain_text(code):
    seen = []
    mapping = {**MAPPING, "read": {**MAPPING["read"],
                                    "args": {**MAPPING["read"]["args"], "format": "full"}}}

    def call(_server, _tool, args, *, timeout):
        seen.append(dict(args))
        if args.get("format") == "full":
            return {"ok": False, "error": code}
        return {"ok": True, "result": json.dumps({"id": "ab12", "headers": {
            "from": "Friend <friend@example.test>", "subject": "Long note",
            "date": "Sun, 29 Nov 2026 12:00:00 +0000"}, "text": "Read the summary."})}

    mail = GenericMcpMailProvider(call, "apollo-gmail", mapping).read("ab12")
    assert mail.subject == "Long note" and mail.body == "Read the summary."
    assert [args.get("format") for args in seen] == ["full", None]


def test_reviewed_reply_maps_to_broker_and_never_claims_mail_was_sent():
    calls = []
    mapping = {**MAPPING, "reply": {"tool": "gmail_reply", "args": {
        "account": "123", "message_id": "{message_id}", "body": "{body}"}, "parser": "json",
        "review_url_prefix": "https://review.example.test/"}}

    def call(server, tool, args, *, timeout):
        calls.append((server, tool, args))
        return {"ok": True, "result": {"action_id": "a" * 64, "status": "pending",
                                     "review_url": "https://review.example.test/" + "a" * 64}}

    read = GenericMcpMailProvider(call, "apollo-gmail", mapping)
    assert read.capabilities()["reply"] is False
    with pytest.raises(ProviderError, match="no reviewed reply"):
        read.reply("ab12", "I can help.")
    write = GenericMcpMailProvider(call, "apollo-gmail", mapping, allow_write=True)
    assert write.capabilities()["reply"] is True and write.capabilities()["attach"] is False
    result = write.reply("ab12", "I can help.")
    assert result["status"] == "pending" and result["review_url"].startswith("https://")
    assert calls == [("apollo-gmail", "gmail_reply", {"account": "123", "message_id": "ab12", "body": "I can help."})]
    with pytest.raises(ProviderError, match="one recipient"):
        write.reply("ab12", "I can help.", reply_all=True)
    bad = GenericMcpMailProvider(lambda *_a, **_kw: {"ok": True, "result": {
        "action_id": "a" * 64, "status": "pending", "review_url": "https://different.example.test/" + "a" * 64}},
        "apollo-gmail", mapping, allow_write=True)
    with pytest.raises(ProviderError, match="reviewable reply"):
        bad.reply("ab12", "I can help.")


@pytest.mark.parametrize("raw", [
    {"ok": True, "result": "not JSON"},
    {"ok": True, "result": json.dumps({"unexpected": True})},
    {"ok": True, "result": json.dumps({"messages": []}), "truncated": True},
])
def test_malformed_or_truncated_native_result_fails_closed(raw):
    provider = GenericMcpMailProvider(lambda *_a, **_kw: raw, "apollo-gmail", MAPPING)
    with pytest.raises(ProviderError):
        provider.search("in:inbox")


def test_broker_reconnection_is_a_read_error_not_an_empty_mailbox():
    provider = GenericMcpMailProvider(
        lambda *_args, **_kwargs: {"ok": True, "result": {"connection_required": True}},
        "apollo-gmail", MAPPING)
    with pytest.raises(ProviderError, match="connection required"):
        provider.search("in:inbox")


def test_paged_search_collects_every_message_before_advancing_the_cursor():
    pages = []

    def call(_server, _tool, args, *, timeout):
        pages.append(args)
        start = 20 if args["page_token"] else 0
        rows = [{"id": f"m{n}", "subject": f"Subject {n}", "from": "sender@example.test",
                 "date": "Sun, 29 Nov 2026 12:00:00 +0000"} for n in range(start, min(start + args["limit"], 21))]
        return {"ok": True, "result": {"messages": rows, **({"nextPageToken": "page-2"} if start == 0 else {})}}

    provider = GenericMcpMailProvider(call, "apollo-gmail", MAPPING)
    assert len(provider.search("in:inbox", max_results=100)) == 21
    assert [row["limit"] for row in pages] == [20, 20]
    assert [row["page_token"] for row in pages] == ["", "page-2"]
    with pytest.raises(ProviderError, match="exceeds max_results"):
        provider.search("in:inbox", max_results=20)
