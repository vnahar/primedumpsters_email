from __future__ import annotations

import signal
import time
import traceback

from . import db, labels, pipeline, slack_client
from .config import get_settings
from .logging_setup import configure, get_logger

log = get_logger(__name__)

_stop = False


def _handle_signal(*_: object) -> None:
    global _stop
    _stop = True
    log.info("shutdown signal received")


def main() -> None:
    settings = get_settings()
    configure(settings.log_level, service="worker")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("worker starting", extra={"max_attempts": settings.max_attempts})
    db.heartbeat("worker", note="started")

    while not _stop:
        job = db.claim_next_job(settings.max_attempts)
        if not job:
            db.heartbeat("worker", note="idle")
            _sleep(settings.worker_idle_sleep_seconds)
            continue
        try:
            pipeline.process(job["message_id"])
            db.heartbeat("worker", note="processed")
        except Exception as exc:
            tb = traceback.format_exc()
            log.exception("pipeline error", extra={"message_id": job["message_id"]})
            db.mark_error(job["message_id"], tb, _backoff_seconds(job["attempts"]))
            try:
                labels.apply(job["message_id"], [labels.ERROR])
            except Exception:
                log.exception("failed to apply error label")
            slack_client.ap_automation(
                f":fire: pipeline error processing {job['message_id']!r} "
                f"-- {type(exc).__name__}: {exc}"
            )

    log.info("worker exiting")


def _backoff_seconds(attempts: int) -> int:
    return min(900, 30 * (2 ** max(0, attempts - 1)))


def _sleep(seconds: int) -> None:
    for _ in range(seconds):
        if _stop:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
