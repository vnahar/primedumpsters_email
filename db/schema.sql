-- AP Inbox Automation -- minimal schema (dedup + queue)
-- See plan: only two tables. Audit goes to supervisord stdout logs.

CREATE TABLE IF NOT EXISTS emails (
    message_id      TEXT PRIMARY KEY,
    content_hash    TEXT UNIQUE NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued',
    attempts        INT  NOT NULL DEFAULT 0,
    last_error      TEXT,
    classification  JSONB,
    parse           JSONB,
    drive_link      TEXT,
    summary         TEXT,
    from_addr       TEXT,
    subject         TEXT,
    received_at     TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS emails_claim_idx
    ON emails (status, next_attempt_at)
    WHERE status = 'queued';

CREATE INDEX IF NOT EXISTS emails_received_idx
    ON emails (received_at);

CREATE TABLE IF NOT EXISTS heartbeats (
    service     TEXT PRIMARY KEY,
    last_beat   TIMESTAMPTZ NOT NULL DEFAULT now(),
    note        TEXT
);
