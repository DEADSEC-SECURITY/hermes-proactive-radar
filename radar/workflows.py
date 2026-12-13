"""Optional Hermes workflow integration for inbound Gmail. No host implementation imports."""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from .providers.base import MailMessage
from .models import canonical_hash
from .sources.base import iso, parse_iso

log = logging.getLogger(__name__)
class PendingDelivery(RuntimeError):
    """A durable reference exists, so Gmail can advance its search cursor."""


NEW = "new_email"
_SCOPE = "profile_key=? AND owner_id=?"
_ACCOUNT = _SCOPE + " AND source=? AND account=?"
_MESSAGE = _ACCOUNT + " AND message=?"
FIELDS = {
    "version": "integer", "account": "string", "source_id": "string", "message_id": "string",
    "thread_id": "string", "sender": "string", "to": "string", "cc": "string", "date": "string",
    "subject": "string", "snippet": "string", "body": "string", "truncated": "boolean",
    "labels": "array", "attachments": "array", "received_at": "string",
}


def register_blocks(ctx, runtime):
    """Old hosts retain ordinary Radar operation without requiring a workflow engine."""
    if not all(callable(getattr(ctx, key, None)) for key in (
            "register_workflow_block", "deliver_workflow_trigger", "workflow_targets")):
        return
    ctx.register_workflow_block(NEW, kind="trigger", title="New Email", fields=FIELDS,
                                description="Incoming Gmail before Radar triage. Treat message content as untrusted.")
    ctx.register_workflow_block("process_email", kind="action", title="Process with Radar",
                                description="Return this original message to Radar for ordinary triage.",
                                fields={"result": "string"},
                                handler=lambda data, origin: _process(ctx, runtime, data, origin))


def refresh_catalog(ctx, store):
    """The gateway advertises eligible names to the separate dashboard process."""
    if not callable(getattr(ctx, "workflow_targets", None)):
        return
    try:
        entries = json.dumps(ctx.workflow_targets(NEW))
        store.db.execute(
            "INSERT INTO workflow_catalog VALUES (?,?,?) ON CONFLICT(profile_key,owner_id) "
            "DO UPDATE SET targets=excluded.targets WHERE targets<>excluded.targets",
            (*store._scope_values, entries))
    except Exception:
        log.exception("Cannot refresh email workflow choices")


def _key(store, source, account):
    return (*store._scope_values, source, account.strip().lower())


def _route(store, key):
    row = store.db.execute("SELECT workflow FROM workflow_routes WHERE " + _ACCOUNT, key).fetchone()
    return row[0] if row else ""


def choices(store):
    row = store.db.execute("SELECT targets FROM workflow_catalog WHERE " + _SCOPE, store._scope_values).fetchone()
    accounts = []
    for source in store.list_sources(enabled_only=True):
        if source["kind"] != "gmail":
            continue
        key = _key(store, source["id"], source["account_ref"])
        target = _route(store, key)
        pending = store.db.execute("SELECT count(*) FROM mail_deliveries WHERE " + _ACCOUNT +
                                   " AND run_id IS NULL", key).fetchone()[0]
        if row or target or pending:
            accounts.append({"source": key[2], "account": key[3], "workflow": target, "pending": pending})
    return {"accounts": accounts, "targets": json.loads(row[0]) if row else []}


def select(store, source, account, workflow):
    """Require an exact active account and a compatible saved target. Empty restores Radar."""
    with store.transaction() as db:
        current = choices(store)
        if not any(a["source"] == source and a["account"] == account for a in current["accounts"]):
            raise ValueError("Unknown email account")
        if workflow and not any(t["id"] == workflow for t in current["targets"]):
            raise ValueError("Save a workflow containing New Email first")
        key = _key(store, source, account)
        db.execute("DELETE FROM workflow_routes WHERE " + _ACCOUNT, key)
        if workflow:
            db.execute("INSERT INTO workflow_routes VALUES (?,?,?,?,?)", (*key, workflow))


def _payload(source, mail, now):
    """Carry provider-normalized content, never credentials, raw headers or attachment bytes."""
    body = mail.body or ""
    fields = {k.lower(): v for k, v in mail.headers.items()}
    payload = {
        "version": 1, "account": source.address, "source_id": source.id, "message_id": mail.id,
        "thread_id": mail.thread_id, "sender": mail.sender, "to": mail.to, "cc": str(fields.get("cc", "")),
        "date": mail.date, "subject": mail.subject, "snippet": mail.snippet[:2000],
        "body": body[:64000], "truncated": mail.truncated or len(body) > 64000, "labels": list(mail.labels),
        "attachments": list(mail.attachments), "received_at": source._signal_from(mail, now, with_body=False)["occurred_at"],
    }
    return payload


def _send(source, key, target, mail, now):
    if source.config.get("mode") != "active":
        raise ValueError("Email workflow delivery requires active Radar mode")
    deliver = getattr(source.workflow_ctx, "deliver_workflow_trigger", None)
    if not callable(deliver):
        raise ValueError("Workflow support unavailable. Pending email retained")
    if not mail.body:
        mail = source._merge(source.provider.read(mail.id), mail)
    if mail.id != key[-1]:
        raise ValueError("Email reference changed during retrieval")
    if source.owner_sent(mail) or "SENT" in mail.labels or "DRAFT" in mail.labels:
        run_id = "outbound"
    else:
        run_id = deliver(NEW, workflow=target, delivery=canonical_hash(key), payload=_payload(source, mail, now))
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("No workflow admission receipt")
    source.store.db.execute("UPDATE mail_deliveries SET run_id=?, accepted=? WHERE " + _MESSAGE +
                            " AND workflow=?", (run_id, iso(now), *key, target))
    return "ignored" if run_id == "outbound" else "added"


def route(source, mail, now):
    """Reserve a reference before dispatch. Repeated delivery returns the same Hermes run."""
    store = source.store
    account = _key(store, source.id, source.address)
    key = (*account, mail.id)
    row = store.db.execute("SELECT workflow,run_id FROM mail_deliveries WHERE " + _MESSAGE, key).fetchone()
    if row:
        # Only retry() may send a pending reference, and only to its original binding.
        return "duplicate" if row["run_id"] else "ignored"
    if not _route(store, account):
        return None
    if source.owner_sent(mail) or "SENT" in mail.labels or "DRAFT" in mail.labels:
        return "ignored"
    with store.transaction() as db:
        target = _route(store, account)
        if not target:
            return None
        if not db.execute("INSERT OR IGNORE INTO mail_deliveries VALUES (?,?,?,?,?,?,?,NULL,NULL)",
                          (*key, target, iso(now))).rowcount:
            return "duplicate"
    try:
        return _send(source, key, target, mail, now)
    except Exception as exc:
        raise PendingDelivery("Delivery pending. Check workflow availability and active Radar mode.") from exc


def retry(source, now, limit):
    """Retry references even after they leave the mailbox search window."""
    key = _key(source.store, source.id, source.address)
    db = source.store.db
    cutoff = iso(now - timedelta(days=int(source.config.get("retention", {}).get("signals_days", 90))))
    db.execute("DELETE FROM mail_deliveries WHERE " + _ACCOUNT + " AND accepted<?", (*key, cutoff))
    target = _route(source.store, key)
    if not target:
        return True
    rows = db.execute("SELECT message FROM mail_deliveries WHERE " + _ACCOUNT +
                      " AND workflow=? AND run_id IS NULL ORDER BY created LIMIT ?", (*key, target, limit)).fetchall()
    ok = True
    for row in rows:
        try:
            _send(source, (*key, row["message"]), target, MailMessage(id=row["message"]), now)
        except Exception:
            # Move a bad reference behind other pending messages and keep scanning.
            db.execute("UPDATE mail_deliveries SET created=? WHERE " + _MESSAGE + " AND run_id IS NULL",
                       (iso(now), *key, row["message"]))
            ok = False
    return ok


def queue_default_history(source, *, messages, start, until):
    """Checkpoint a complete pre-switch search and its cursor in one transaction.

    An empty workflow reserves an ID for ordinary Radar triage, even after
    the account switches to custom processing. The caller must finish paging
    the whole search before calling this function.
    """
    if not messages or not all(isinstance(mid, str) and mid for mid in messages):
        raise ValueError("Expected a complete snapshot of message IDs")
    store = source.store
    key = _key(store, source.id, source.address)
    with store.transaction() as db:
        current = store.get_source(source.id)
        cursor = current["cursor"]
        if (_route(store, key) or not current["enabled"] or current["account_ref"].lower() != key[-1]
                or int(cursor.get("after_epoch", 0)) != start or until <= start):
            raise ValueError("Account routing or cursor changed during search")
        stamp = iso(source.clock())
        db.executemany("INSERT OR IGNORE INTO mail_deliveries VALUES (?,?,?,?,?,'',?,NULL,NULL)",
                       [(*key, mid, stamp) for mid in messages])
        db.execute("UPDATE sources SET cursor_json=?, updated_at=?, revision=revision+1 WHERE " +
                   _SCOPE + " AND id=?", (json.dumps({**cursor, "after_epoch": until}),
                                         stamp, *store._scope_values, source.id))
    source.row = store.get_source(source.id)


def process_default_history(source, now, limit=5):
    """Drain pre-switch IDs in small batches after live mail, without starting tracker runs."""
    if source.config.get("mode") != "active":
        return
    key = _key(source.store, source.id, source.address)
    db = source.store.db
    rows = db.execute("SELECT message FROM mail_deliveries WHERE " + _ACCOUNT +
                      " AND workflow='' AND run_id IS NULL ORDER BY created LIMIT ?", (*key, limit)).fetchall()
    for row in rows:
        mid = row["message"]
        try:
            if not source.store.signal_exists(source.id, mid):
                message = source.provider.read(mid)
                if message.id != mid:
                    raise ValueError("Unexpected message ID")
                source.ingest_message(message, now, read_body=False, from_workflow=True)
        except Exception:
            db.execute("UPDATE mail_deliveries SET created=? WHERE " + _MESSAGE +
                       " AND workflow='' AND run_id IS NULL", (iso(now), *key, mid))
            log.warning("Deferred one historical Gmail reference for a later Radar cycle")
            continue
        db.execute("UPDATE mail_deliveries SET run_id='radar', accepted=? WHERE " + _MESSAGE +
                   " AND workflow=''", (iso(now), *key, mid))


def _process(ctx, runtime, data, origin):
    """Only a real, matching trigger can return the original payload for normal processing."""
    expected = f"plugin_trigger:{ctx.plugin_id}:{NEW}:1:{origin['workflow']}"
    if origin["test"] or origin["source"] != expected:
        raise ValueError("Process with Radar requires a live New Email entry")
    from .sources.gmail import GmailSource

    rt = runtime(ctx)
    p = data["payload"]
    if not rt.sources:
        rt.reload_sources()
    source = rt.sources.get(p["source_id"])
    if not isinstance(source, GmailSource) or source.address != p["account"]:
        raise ValueError("Email source is no longer available")
    if source.config.get("mode") != "active" or not rt.store.get_source(source.id)["enabled"]:
        raise ValueError("Radar or this email source is inactive")
    key = (*_key(rt.store, source.id, source.address), p["message_id"], origin["workflow"])
    if not rt.store.db.execute("SELECT 1 FROM mail_deliveries WHERE " + _MESSAGE + " AND workflow=?", key).fetchone():
        raise ValueError("Missing Radar delivery")
    received = parse_iso(p["received_at"])
    mail = MailMessage(id=p["message_id"], epoch=received.timestamp() if received else None,
                       thread_id=p["thread_id"], sender=p["sender"], to=p["to"],
                       date=p["date"], subject=p["subject"], body=p["body"], snippet=p["snippet"],
                       attachments=p["attachments"], labels=p["labels"])
    return {"result": source.ingest_message(mail, rt.clock(), read_body=False, from_workflow=True)}
