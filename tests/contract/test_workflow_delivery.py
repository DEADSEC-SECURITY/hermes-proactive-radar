"""Exercise both sides of the optional trigger with a synthetic provider and real stores."""
import host_bootstrap  # noqa: F401
from datetime import datetime, timezone
from inspect import signature

import pytest

from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
from hermes_constants import get_hermes_home
from radar import workflows
from radar.identity import PLUGIN_ID
from radar.providers.base import MailMessage
from radar.sources.gmail import GmailSource
from radar.store import Store, Scope

pytestmark = pytest.mark.skipif(not hasattr(PluginContext, "register_workflow_block"),
                                reason="This host predates workflow plugin blocks")


def test_email_branches_in_saved_graph_without_entering_radar_triage(monkeypatch, tmp_path):
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli.workflows import blocks, runner
    from hermes_cli.workflows.store import Store as Graphs

    now = datetime.now(timezone.utc)
    store = Store(tmp_path / "radar.sqlite3", Scope("example", "owner"))
    with bind_profile_scope(tmp_path, hydrate_secrets=False):
        manager = get_plugin_manager()
        monkeypatch.setattr(manager, "_discovered", True)
        ctx = PluginContext(PluginManifest(name=PLUGIN_ID), manager)
        store.sync_source(source_id="work", kind="gmail", account_ref="user@example.org",
                          config={"address": "user@example.org"}, resource_scope={"accounts": ["user@example.org"]},
                          retention_days=30, enabled=True, operations=["gmail.read"], now=now.isoformat())
        source = GmailSource(store.get_source("configured:work"), {"mode": "active"},
                             store, workflow_ctx=ctx, provider=None)
        workflows.register_blocks(ctx)
        home = get_hermes_home()
        entry = next(b for b in blocks.catalog(home) if b["block"] == PLUGIN_ID + ":new_email")
        if "icon" in signature(ctx.register_workflow_block).parameters:
            assert entry["icon"] == "mail"
        graphs = Graphs(home)
        graphs.save({"id": "intake", "name": "Email intake", "scenario": {"version": 1, "steps": [
            {"id": "inbox", "kind": "plugin_trigger", "config": {"block": PLUGIN_ID + ":new_email", "version": 1}},
            {"id": "branch", "kind": "if", "config": {"path": "payload.subject", "op": "eq", "value": "Shipped"}},
        ], "edges": [{"source": "inbox", "target": "branch"}]}})
        workflows.refresh_catalog(ctx, store)
        workflows.select(store, source.id, source.address, "intake")
        # Force a restart between admission and execution.
        monkeypatch.setattr(runner, "dispatch", lambda *_: None)
        for mid, title in [("1", "Shipped"), ("2", "Interview invitation")]:
            message = MailMessage(id=mid, subject=title, sender="sender@example.org", body="Synthetic text")
            assert source.ingest_message(message, now) == "added"
            assert source.ingest_message(message, now) == "duplicate"
        assert not store.list_signals()
        runs = graphs.history("intake")
        assert len(runs) == 2
        for run in runs:
            runner.advance(home, run["id"])
            state = graphs.read(run["id"])
            assert state["status"] == "completed"
            expected = "true" if state["payload"]["subject"] == "Shipped" else "false"
            assert state["nodes"]["branch"]["port"] == expected
        assert not store.list_signals()
    store.close()
