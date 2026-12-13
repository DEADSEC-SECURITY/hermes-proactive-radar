-- The dashboard and gateway share only source bindings, catalog metadata and receipts.
CREATE TABLE IF NOT EXISTS workflow_catalog (
    profile_key TEXT NOT NULL, owner_id TEXT NOT NULL, targets TEXT NOT NULL,
    PRIMARY KEY (profile_key, owner_id)
);
CREATE TABLE IF NOT EXISTS workflow_routes (
    profile_key TEXT NOT NULL, owner_id TEXT NOT NULL, source TEXT NOT NULL,
    account TEXT NOT NULL, workflow TEXT NOT NULL,
    PRIMARY KEY (profile_key, owner_id, source, account)
);
CREATE TABLE IF NOT EXISTS mail_deliveries (
    profile_key TEXT NOT NULL, owner_id TEXT NOT NULL, source TEXT NOT NULL,
    account TEXT NOT NULL, message TEXT NOT NULL, workflow TEXT NOT NULL,
    created TEXT NOT NULL, run_id TEXT, accepted TEXT,
    PRIMARY KEY (profile_key, owner_id, source, account, message)
);
CREATE INDEX IF NOT EXISTS mail_outbox ON mail_deliveries
    (profile_key, owner_id, source, account, workflow, created) WHERE run_id IS NULL;
