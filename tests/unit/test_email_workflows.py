from types import SimpleNamespace

import pytest

from conftest import NOW, active_config
from radar import workflows
from radar.providers.base import MailMessage
from radar.scheduler import sync_configured_sources
from radar.sources.gmail import GmailSource
from test_panel_api import _client


class Host:
    plugin_id = "mail-plugin"

    def __init__(self):
        self.blocks = {}
        self.events = {}
        self.offline = False

    def register_workflow_block(self, name, **options):
        self.blocks[name] = options

    def workflow_targets(self, key):
        assert key == "new_email"
        return [{"id": "flow", "name": "Intake"}]

    def deliver_workflow_trigger(self, key, **event):
        assert key == "new_email"
        self.events.setdefault(event["delivery"], event)
        if self.offline:
            raise RuntimeError("lost receipt")
        return "run-1"


def setup(store, host):
    cfg = active_config(sources=[
        {"id": key, "kind": "gmail", "address": key + "@example.org", "server": key}
        for key in ("work", "home")
    ])
    sync_configured_sources(store, cfg, NOW)
    sources = {s["id"]: GmailSource(s, cfg, store, workflow_ctx=host, provider=SimpleNamespace(
        read=lambda key: mail(key), search=lambda *args, **kwargs: [])) for s in store.list_sources()}
    rt = SimpleNamespace(sources=sources, config=cfg, clock=lambda: NOW, store=store)
    workflows.register_blocks(host, lambda ctx: rt)
    workflows.refresh_catalog(host, store)
    return cfg, sources["configured:work"], sources["configured:home"]


def mail(key="m1", subject="An update on your application"):
    return MailMessage(id=key, sender="no-reply@example.org", thread_id="t1", subject=subject,
                       body="We have decided to proceed with other candidates.",
                       headers={"Cc": "cc@example.org", "Authentication-Results": "private"},
                       attachments=["notice.pdf"])


def enable(store):
    workflows.select(store, "configured:work", "work@example.org", "flow")


def test_dashboard_selects_only_compatible_workflows_for_one_active_account(store, monkeypatch, tmp_path):
    host = Host()
    cfg, work, home = setup(store, host)
    client, _ = _client(monkeypatch, store, cfg, tmp_path)
    url = "/api/plugins/hermes-proactive-radar"
    settings = client.get(url + "/board").json()["email_processing"]
    assert len(settings["accounts"]) == 2
    assert settings["targets"] == host.workflow_targets("new_email")
    data = {"source": work.id, "account": work.address, "workflow": "flow"}
    endpoint = url + "/email-processing"
    for changes in [{"workflow": "missing"}, {"account": home.address}]:
        assert client.put(endpoint, json={**data, **changes}).status_code == 409
    cfg["mode"] = "shadow"
    assert client.put(endpoint, json=data).status_code == 409
    cfg["mode"] = "active"
    assert client.put(endpoint, json=data).status_code == 200
    assert work.ingest_message(mail(), NOW) == "added"
    assert work.ingest_message(mail(), NOW) == "duplicate"
    assert home.ingest_message(mail(), NOW) == "ignored"
    assert len(host.events) == 1
    payload = next(iter(host.events.values()))["payload"]
    assert payload["body"] == mail().body and payload["cc"] == "cc@example.org"
    assert payload["attachments"] == ["notice.pdf"] and "private" not in str(payload)
    assert store.list_signals()[0]["source_id"] == home.id
    assert client.put(endpoint, json={**data, "workflow": ""}).status_code == 200
    assert work.ingest_message(mail("m2"), NOW) == "ignored"


def test_lost_receipt_retries_same_delivery_outside_search_and_never_falls_back(store):
    host = Host()
    _, work, _ = setup(store, host)
    enable(store)
    host.offline = True
    with pytest.raises(RuntimeError):
        work.ingest_message(mail(), NOW)
    assert not store.list_signals()
    assert work.sync(NOW).error
    assert sum(x["pending"] for x in workflows.choices(store)["accounts"]) == 1
    host.offline = False
    assert not work.sync(NOW).error
    assert work.ingest_message(mail(), NOW) == "duplicate"
    assert len(host.events) == 1 and not store.list_signals()


def test_sent_mail_and_drafts_never_trigger_and_large_body_is_bounded(store):
    host = Host()
    _, work, _ = setup(store, host)
    enable(store)
    for message in [MailMessage(id="out", sender=work.address), MailMessage(id="sent", labels=["SENT"]),
                    MailMessage(id="draft", labels=["DRAFT"])]:
        assert work.ingest_message(message, NOW) == "ignored"
    assert not host.events
    long = mail()
    long.body = "x" * 70000
    work.ingest_message(long, NOW)
    payload = next(iter(host.events.values()))["payload"]
    assert payload["truncated"] and len(payload["body"]) == 64000


def test_return_to_radar_requires_live_entry_and_never_retriggers(store):
    host = Host()
    _, work, _ = setup(store, host)
    enable(store)
    work.ingest_message(mail(subject="Your order shipped"), NOW)
    event = next(iter(host.events.values()))
    process = host.blocks["process_email"]["handler"]
    origin = {"workflow": "flow", "source": "plugin_trigger:mail-plugin:new_email:1:flow", "test": False}
    for change in [{"test": True}, {"source": "manual"}, {"source": "plugin_trigger:another:new_email:1:flow"}]:
        with pytest.raises(ValueError):
            process(event, {**origin, **change})
    assert process(event, origin) == {"result": "added"}
    assert process(event, origin) == {"result": "duplicate"}
    assert len(host.events) == len(store.list_signals()) == 1


def test_older_host_and_disabled_mode(store):
    workflows.register_blocks(object(), None)
    host = Host()
    cfg, work, _ = setup(store, host)
    enable(store)
    cfg["mode"] = "shadow"
    with pytest.raises(workflows.PendingDelivery, match="active"):
        work.ingest_message(mail(), NOW)
    assert not host.events and not store.list_signals()


def test_unavailable_workflow_does_not_block_inbox_or_reroute_pending_mail(store):
    host = Host()
    _, work, _ = setup(store, host)
    enable(store)
    host.offline = True
    work.provider.search = lambda *args, **kwargs: [mail("A"), mail("a")]
    result = work.sync(NOW)
    assert result.error and result.seen == 2
    assert len(host.events) == 2
    workflows.select(store, work.id, work.address, "")
    work.provider.search = lambda *args, **kwargs: [mail("A"), mail("new", "Shipped")]
    assert not work.sync(NOW).error
    assert [signal["external_ref"] for signal in store.list_signals()] == ["new"]
    assert sum(x["pending"] for x in workflows.choices(store)["accounts"]) == 2
    enable(store)
    host.offline = False
    assert not work.sync(NOW).error
    assert sum(x["pending"] for x in workflows.choices(store)["accounts"]) == 0
    assert len(host.events) == 2


def test_connector_truncation_and_safe_attachment_metadata_reach_the_workflow(store):
    from radar.providers.generic_mcp import _json_message

    host = Host()
    _, work, _ = setup(store, host)
    enable(store)
    message = _json_message({"id": "incoming", "body": "a" * 25000,
                             "headers": {"Cc": "user@example.org", "X-Private": "sensitive"},
                             "attachments": [{"filename": "order.pdf", "data": "private-bytes"}]})
    work.ingest_message(message, NOW)
    payload = next(iter(host.events.values()))["payload"]
    assert payload["truncated"] and len(payload["body"]) == 20000
    assert payload["attachments"] == ["order.pdf"] and payload["cc"] == "user@example.org"
    assert "private-bytes" not in str(payload) and "sensitive" not in str(payload)


def test_complete_history_is_reserved_atomically_and_never_hits_the_new_workflow(store):
    host = Host()
    _, work, _ = setup(store, host)
    with pytest.raises(ValueError, match="cursor"):
        workflows.queue_default_history(work, messages=["old"], start=5, until=9)
    workflows.queue_default_history(work, messages=["old", "retry"], start=0, until=9)
    assert work.cursor["after_epoch"] == 9
    enable(store)
    work.provider.search = lambda *a, **kw: [mail("old"), mail("new")]
    work.provider.read = lambda mid: mail(mid if mid == "old" else "wrong")
    work.sync(NOW)
    assert [x["payload"]["message_id"] for x in host.events.values()] == ["new"]
    assert sum(x["pending"] for x in workflows.choices(store)["accounts"]) == 1
    work.provider.read = mail
    work.sync(NOW)
    assert {s["external_ref"] for s in store.list_signals()} == {"old", "retry"}
    assert len(host.events) == 1
    assert not any(x["pending"] for x in workflows.choices(store)["accounts"])
