from __future__ import annotations

import httpx

from .config import get_settings
from .logging_setup import get_logger

log = get_logger(__name__)


def _post(webhook_url: str, text: str) -> None:
    if not webhook_url:
        log.info("slack webhook not configured; skipping", extra={"text": text[:200]})
        return
    try:
        resp = httpx.post(webhook_url, json={"text": text}, timeout=10)
        if resp.status_code >= 400:
            log.warning("slack post failed", extra={"status": resp.status_code, "body": resp.text})
    except Exception as exc:
        log.warning("slack post error", extra={"err": str(exc)})


def payments_team(text: str) -> None:
    _post(get_settings().slack_webhook_payments_team, text)


def ap_automation(text: str) -> None:
    _post(get_settings().slack_webhook_ap_automation, text)
