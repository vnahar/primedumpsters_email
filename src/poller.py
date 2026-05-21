from __future__ import annotations

import signal
import time
from datetime import datetime, timezone

from . import db, gmail_client, labels
from .config import get_settings
from .hashing import content_hash
from .logging_setup import configure, get_logger

log = get_logger(__name__)

_stop = False


def _handle_signal(*_: object) -> None:
    global _stop
    _stop = True
    log.info("shutdown signal received")


def main() -> None:
    settings = get_settings()
    configure(settings.log_level, service="poller")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("poller starting", extra={"interval": settings.gmail_poll_interval_seconds})
    labels.ensure_all()
    db.heartbeat("poller", note="started")

    while not _stop:
        try:
            cycle()
        except Exception:
            log.exception("poll cycle failed")
        db.heartbeat("poller")
        _sleep(settings.gmail_poll_interval_seconds)
    log.info("poller exiting")


def cycle() -> None:
    settings = get_settings()
    query = settings.gmail_poll_query
    ids = gmail_client.list_message_ids(query, max_results=settings.gmail_batch_size)
    log.info("poll cycle", extra={"found": len(ids)})
    for mid in ids:
        try:
            handle_message(mid)
        except Exception:
            log.exception("error handling message id", extra={"message_id": mid})


def handle_message(message_id: str) -> None:
    fetched = gmail_client.fetch_email(message_id)
    h = content_hash(
        from_addr=fetched.from_addr,
        subject=fetched.subject,
        internal_date_ms=fetched.internal_date_ms,
        attachment_bytes=[a.data for a in fetched.attachments],
    )
    received_iso = datetime.fromtimestamp(
        fetched.internal_date_ms / 1000.0, tz=timezone.utc
    ).isoformat()
    inserted = db.insert_email(
        message_id=fetched.message_id,
        content_hash=h,
        from_addr=fetched.from_addr,
        subject=fetched.subject,
        received_at_iso=received_iso,
    )
    if inserted:
        log.info("enqueued", extra={"message_id": message_id, "content_hash": h})
    else:
        labels.apply(message_id, [labels.DUPLICATE])
        log.info("duplicate content_hash -- labeled and skipped",
                 extra={"message_id": message_id, "content_hash": h})


def _sleep(seconds: int) -> None:
    for _ in range(seconds):
        if _stop:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
