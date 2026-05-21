from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import get_settings

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        settings = get_settings()
        _pool = ConnectionPool(
            conninfo=settings.dsn,
            min_size=1,
            max_size=8,
            kwargs={"row_factory": dict_row},
        )
    return _pool


@contextmanager
def conn() -> Iterator[psycopg.Connection]:
    with pool().connection() as c:
        yield c


def insert_email(
    *,
    message_id: str,
    content_hash: str,
    from_addr: str,
    subject: str,
    received_at_iso: str | None,
) -> bool:
    """Returns True if inserted, False if content_hash already existed (duplicate)."""
    with conn() as c, c.cursor() as cur:
        cur.execute(
            """
            INSERT INTO emails (message_id, content_hash, from_addr, subject, received_at)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (content_hash) DO NOTHING
            RETURNING message_id
            """,
            (message_id, content_hash, from_addr, subject, received_at_iso),
        )
        return cur.fetchone() is not None


def claim_next_job(max_attempts: int) -> dict[str, Any] | None:
    """Atomically claim the next queued email row using FOR UPDATE SKIP LOCKED."""
    with conn() as c, c.cursor() as cur:
        cur.execute(
            """
            WITH claimed AS (
                SELECT message_id FROM emails
                WHERE status = 'queued'
                  AND attempts < %s
                  AND next_attempt_at <= now()
                ORDER BY received_at NULLS LAST, created_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE emails
               SET status = 'processing',
                   attempts = attempts + 1,
                   updated_at = now()
             WHERE message_id IN (SELECT message_id FROM claimed)
             RETURNING *
            """,
            (max_attempts,),
        )
        return cur.fetchone()


def mark_done(message_id: str) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            "UPDATE emails SET status='done', last_error=NULL, updated_at=now() "
            "WHERE message_id=%s",
            (message_id,),
        )


def mark_skipped(message_id: str, reason: str) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            "UPDATE emails SET status='skipped', last_error=%s, updated_at=now() "
            "WHERE message_id=%s",
            (reason, message_id),
        )


def mark_error(message_id: str, error: str, backoff_seconds: int) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            """
            UPDATE emails
               SET status = CASE WHEN attempts >= %s THEN 'error' ELSE 'queued' END,
                   last_error = %s,
                   next_attempt_at = now() + (%s || ' seconds')::interval,
                   updated_at = now()
             WHERE message_id = %s
            """,
            (get_settings().max_attempts, error, backoff_seconds, message_id),
        )


def save_classification(message_id: str, data: dict[str, Any], summary: str | None) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            "UPDATE emails SET classification=%s, summary=%s, updated_at=now() "
            "WHERE message_id=%s",
            (json.dumps(data), summary, message_id),
        )


def save_parse(message_id: str, data: dict[str, Any], drive_link: str | None) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            "UPDATE emails SET parse=%s, drive_link=%s, updated_at=now() "
            "WHERE message_id=%s",
            (json.dumps(data), drive_link, message_id),
        )


def heartbeat(service: str, note: str | None = None) -> None:
    with conn() as c, c.cursor() as cur:
        cur.execute(
            """
            INSERT INTO heartbeats (service, last_beat, note)
            VALUES (%s, now(), %s)
            ON CONFLICT (service) DO UPDATE
              SET last_beat = EXCLUDED.last_beat, note = EXCLUDED.note
            """,
            (service, note),
        )


def get_heartbeats() -> list[dict[str, Any]]:
    with conn() as c, c.cursor() as cur:
        cur.execute("SELECT service, last_beat, note FROM heartbeats")
        return list(cur.fetchall())


def queue_stats() -> dict[str, int]:
    with conn() as c, c.cursor() as cur:
        cur.execute("SELECT status, COUNT(*)::int AS n FROM emails GROUP BY status")
        return {row["status"]: row["n"] for row in cur.fetchall()}
