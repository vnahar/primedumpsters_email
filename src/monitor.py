from __future__ import annotations

import signal
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import db, slack_client, zoho_client
from .config import get_settings
from .logging_setup import configure, get_logger

log = get_logger(__name__)

_stop = False
_last_summary_date: str | None = None
_last_vendor_refresh_date: str | None = None


def _handle_signal(*_: object) -> None:
    global _stop
    _stop = True
    log.info("shutdown signal received")


def main() -> None:
    settings = get_settings()
    configure(settings.log_level, service="monitor")
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("monitor starting")
    db.heartbeat("monitor", note="started")

    while not _stop:
        try:
            cycle()
        except Exception:
            log.exception("monitor cycle failed")
        db.heartbeat("monitor")
        _sleep(settings.monitor_interval_seconds)
    log.info("monitor exiting")


def cycle() -> None:
    settings = get_settings()
    now_local = datetime.now(ZoneInfo(settings.tz))

    _check_heartbeats(now_local)
    _maybe_post_daily_summary(now_local)
    _maybe_refresh_vendors_cache(now_local)


def _check_heartbeats(now_local: datetime) -> None:
    settings = get_settings()
    if not _is_business_hours(now_local):
        return
    stale_after = timedelta(minutes=settings.heartbeat_stale_minutes)
    now_utc = datetime.now(timezone.utc)
    rows = db.get_heartbeats()
    seen = {row["service"]: row["last_beat"] for row in rows}
    for svc in ("poller", "worker", "monitor"):
        last = seen.get(svc)
        if last is None:
            slack_client.ap_automation(
                f":warning: no heartbeat from `{svc}` -- service may not be running"
            )
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if now_utc - last > stale_after:
            slack_client.ap_automation(
                f":warning: `{svc}` heartbeat stale -- last beat {last.isoformat()} "
                f"({int((now_utc - last).total_seconds() / 60)} minutes ago)"
            )


def _maybe_post_daily_summary(now_local: datetime) -> None:
    global _last_summary_date
    if now_local.hour != 18:
        return
    date_str = now_local.strftime("%Y-%m-%d")
    if _last_summary_date == date_str:
        return
    stats = db.queue_stats()
    lines = [f":bar_chart: AP daily summary ({date_str})"]
    for status in ("queued", "processing", "done", "error", "skipped"):
        lines.append(f"  - {status}: {stats.get(status, 0)}")
    slack_client.ap_automation("\n".join(lines))
    _last_summary_date = date_str


def _maybe_refresh_vendors_cache(now_local: datetime) -> None:
    global _last_vendor_refresh_date
    if now_local.hour != 2:
        return
    date_str = now_local.strftime("%Y-%m-%d")
    if _last_vendor_refresh_date == date_str:
        return
    try:
        zoho_client.refresh_vendors_cache()
        _last_vendor_refresh_date = date_str
    except Exception:
        log.exception("vendors cache refresh failed")


def _is_business_hours(now_local: datetime) -> bool:
    return now_local.weekday() < 5 and 8 <= now_local.hour < 18


def _sleep(seconds: int) -> None:
    for _ in range(seconds):
        if _stop:
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
