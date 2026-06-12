#!/usr/bin/env python3
"""Continuous AP queue worker.

Gmail labels are the queue:
  - "ap-queue"     -> work to do (a Gmail filter applies this on arrival)
  - "ap-processed" -> we created the AP_Emails record successfully
  - "ap-failed"    -> something blew up; human review needed

The worker polls `label:ap-queue` every N seconds, processes each message
through the same analyze_email -> find_vendor -> create_record -> attach
pipeline that dryrun.py uses, then relabels the Gmail message.

Defense-in-depth: each created AP_Emails record carries a 16-char hash in
its Summary derived from (internal_date_ms + subject). If a message somehow
re-enters the queue (manual re-labeling, or label sync hiccup), the hash
search short-circuits and avoids creating a duplicate.

Start-date floor: emails before 2026/06/01 are filtered out at the Gmail
query, so legacy mail never enters the pipeline.

Run with:
    primedump-env/bin/python scripts/queue_worker.py --interval 60

Or one-shot for cron/smoke tests:
    primedump-env/bin/python scripts/queue_worker.py --once
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import openai_client, zoho_client
from src.config import get_settings
from src.google_clients import fetch_email, gmail, list_message_ids
from src.secrets import ensure_openai_key

QUEUE_LABEL     = "ap-queue"
PROCESSED_LABEL = "ap-processed"
FAILED_LABEL    = "ap-failed"
START_DATE      = "2026/06/01"

log = logging.getLogger("queue_worker")


# --- helpers --------------------------------------------------------------


def is_pdf(att) -> bool:
    mime = (att.mime_type or "").lower()
    name = (att.filename or "").lower()
    return mime == "application/pdf" or name.endswith(".pdf")


def is_image(att) -> bool:
    mime = (att.mime_type or "").lower()
    name = (att.filename or "").lower()
    return mime.startswith("image/") or name.endswith(
        (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff"))


def sender_email(from_addr: str) -> str:
    m = re.search(r"<([^>]+)>", from_addr or "")
    return (m.group(1) if m else (from_addr or "")).strip()


def email_hash(internal_date_ms: int, subject: str) -> str:
    """Deterministic 16-char hash from send-time + subject. Used as a dedup
    fingerprint stored in AP_Emails.Summary."""
    raw = f"{int(internal_date_ms)}|{(subject or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def already_processed(h: str) -> str | None:
    """Return existing AP_Emails id if a record with this hash exists."""
    try:
        r = zoho_client._api("GET", "/crm/v6/AP_Emails/search",
                             params={"word": f"hash:{h}"})
        if r.status_code == 200:
            data = (r.json() or {}).get("data") or []
            if data:
                return data[0].get("id")
    except Exception as exc:
        log.warning("hash dedup check failed: %s", exc)
    return None


# --- Gmail label plumbing -------------------------------------------------


def resolve_or_create_labels(svc, user: str) -> dict[str, str]:
    """Map label names -> Gmail label ids. Auto-create any that don't exist."""
    existing = {l["name"]: l["id"] for l in
                svc.users().labels().list(userId=user).execute().get("labels", [])}
    out: dict[str, str] = {}
    for name in (QUEUE_LABEL, PROCESSED_LABEL, FAILED_LABEL):
        if name in existing:
            out[name] = existing[name]
        else:
            log.info("creating Gmail label: %s", name)
            resp = svc.users().labels().create(
                userId=user,
                body={"name": name,
                      "labelListVisibility": "labelShow",
                      "messageListVisibility": "show"},
            ).execute()
            out[name] = resp["id"]
    return out


def relabel(svc, user: str, mid: str, add_id: str, remove_ids: list[str]) -> None:
    svc.users().messages().modify(
        userId=user, id=mid,
        body={"addLabelIds": [add_id], "removeLabelIds": remove_ids},
    ).execute()


# --- core: process one message --------------------------------------------


def process_one(mid: str) -> tuple[bool, str]:
    """Process one Gmail message end-to-end.
    Returns (success, info_string). On success, info is the AP_Emails id."""
    fe = fetch_email(mid)
    h = email_hash(fe.internal_date_ms, fe.subject)
    log.info("  hash=%s  subject=%r", h, fe.subject[:80])

    dup = already_processed(h)
    if dup:
        log.info("  duplicate hash -> AP_Emails %s; treating as already done", dup)
        return True, dup

    pdfs   = [a for a in fe.attachments if is_pdf(a)]
    images = [a for a in fe.attachments if is_image(a)]
    se     = sender_email(fe.from_addr)

    analysis = openai_client.analyze_email(
        subject=fe.subject, from_addr=fe.from_addr,
        body_text=fe.cleaned_body[:8000],
        pdf_attachments=pdfs, image_attachments=images,
    )
    h_data = analysis.get("hauler") or {}
    candidate = h_data.get("name_normalized") or h_data.get("name_as_printed", "")
    vendor = zoho_client.find_vendor(
        candidate_name=candidate,
        hauler={"address":  h_data.get("address") or {},
                "addresses": h_data.get("addresses") or [],
                "email":     h_data.get("email", ""),
                "emails":    h_data.get("emails") or [],
                "phone":     h_data.get("phone", ""),
                "phones":    h_data.get("phones") or [],
                "website":   h_data.get("website", "")},
        sender_email=se,
    )
    matched   = vendor.get("matched", False)
    status    = "Auto-Processed" if matched else "Error"
    et        = analysis.get("email_type") or "other"
    extra_tag = "PAST_DUE" if et == "past_due" else ("MISSING_CARD" if et == "missing_card" else "")
    rule      = vendor.get("rule", "")
    if matched:
        diag = (f"Hauler match: CONFIRMED via {rule} "
                f"(conf {vendor.get('confidence', 0):.2f})\nVendor: {vendor.get('name','')}")
        record_tag = f"match:{rule.lower()}" if rule else ""
    else:
        diag = vendor.get("diagnostics", "Hauler match: NOT FOUND")
        record_tag = "unmatched_vendor"

    hauler_email = fe.hauler_email or h_data.get("email", "") or se

    payload = zoho_client.ap_email_payload(
        parse=analysis, classification=analysis, vendor=vendor,
        sender_email=hauler_email, drive_link=fe.gmail_link,
        status=status, extra_summary_tag=extra_tag,
        match_diagnostics=diag, hauler_printed_email=h_data.get("email", ""),
        record_tag=record_tag,
    )
    # Stamp the hash on Summary so future cycles can detect dupes.
    payload["Summary"] = f"[hash:{h}] " + (payload.get("Summary") or "")

    rid = zoho_client.create_record("AP_Emails", payload)
    log.info("  created AP_Emails %s", rid)

    # Attach files
    for att in fe.attachments:
        if is_pdf(att) or is_image(att):
            try:
                zoho_client.attach_file(
                    "AP_Emails", rid, att.filename,
                    att.mime_type or "application/octet-stream", att.data,
                )
                log.info("    attached %r", att.filename)
            except Exception as exc:
                log.warning("    attach failed for %r: %s", att.filename, exc)

    # Hauler_Payments handoff (spec triggers)
    if matched and et in ("missing_card", "past_due", "invoice"):
        try:
            zoho_client.create_hauler_payment(
                ap_email_id=rid, vendor_id=vendor["id"],
                email_type=et,
                is_urgent=bool(analysis.get("is_urgent")),
                sender_type=analysis.get("sender_type", "automated"),
                summary=analysis.get("summary", ""),
            )
            log.info("    Hauler_Payments handoff created")
        except Exception as exc:
            log.warning("    Hauler_Payments handoff failed: %s", exc)

    return True, rid


# --- main loop ------------------------------------------------------------


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--interval", type=int, default=60,
                   help="seconds between polling cycles (default 60)")
    p.add_argument("--max-per-cycle", type=int, default=25,
                   help="cap on messages processed per cycle (default 25)")
    p.add_argument("--once", action="store_true",
                   help="run a single cycle then exit (for cron / smoke tests)")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    ensure_openai_key()
    svc = gmail()
    user = get_settings().gmail_user
    label_ids = resolve_or_create_labels(svc, user)

    log.info("started; queue=%s processed=%s failed=%s interval=%ds start=%s",
             QUEUE_LABEL, PROCESSED_LABEL, FAILED_LABEL, args.interval, START_DATE)

    while True:
        try:
            query = f"label:{QUEUE_LABEL} after:{START_DATE}"
            mids = list_message_ids(query, max_results=args.max_per_cycle)
            if mids:
                log.info("cycle: %d message(s) in queue", len(mids))
            for mid in mids:
                log.info("processing %s", mid)
                try:
                    ok, info = process_one(mid)
                    if ok:
                        relabel(svc, user, mid,
                                label_ids[PROCESSED_LABEL],
                                [label_ids[QUEUE_LABEL]])
                        log.info("  -> processed (AP_Emails %s)", info)
                    else:
                        relabel(svc, user, mid,
                                label_ids[FAILED_LABEL],
                                [label_ids[QUEUE_LABEL]])
                        log.warning("  -> marked failed: %s", info)
                except Exception:
                    log.exception("  -> processing raised; marking failed")
                    try:
                        relabel(svc, user, mid,
                                label_ids[FAILED_LABEL],
                                [label_ids[QUEUE_LABEL]])
                    except Exception:
                        log.exception("  -> ALSO failed to relabel")
        except Exception:
            log.exception("cycle iteration failed")

        if args.once:
            break
        time.sleep(args.interval)

    return 0


if __name__ == "__main__":
    sys.exit(main())
