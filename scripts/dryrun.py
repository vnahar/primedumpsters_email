#!/usr/bin/env python3
"""Process every .eml end-to-end through classify -> parse -> match -> payload.
Validate the planned Zoho POSTs against the live module schema. Stop before
any write. Print a confirm/skip prompt at the end.

Usage:
    primedump-env/bin/python scripts/dryrun.py
    primedump-env/bin/python scripts/dryrun.py --execute   # actually POST after confirm
"""
from __future__ import annotations

import argparse
import email
import hashlib
import json
import re
import sys
import time
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.secrets import ensure_openai_key
ensure_openai_key()

from src import openai_client, zoho_client
from src.config import get_settings
from src.google_clients import Attachment, FetchedEmail, clean_body


def parse_eml(path: Path) -> FetchedEmail:
    """Parse a .eml file into a FetchedEmail."""
    raw = path.read_bytes()
    msg: EmailMessage = email.message_from_bytes(raw, policy=policy.default)  # type: ignore[assignment]
    subject = (msg.get("Subject") or "").strip()
    from_addr = (msg.get("From") or "").strip()
    to_addr = (msg.get("To") or "").strip()
    reply_to = (msg.get("Reply-To") or "").strip()

    body_text, body_html = "", ""
    attachments: list[Attachment] = []
    for part in msg.walk():
        cdisp = (part.get_content_disposition() or "").lower()
        ctype = part.get_content_type()
        filename = part.get_filename()
        if cdisp == "attachment" or filename:
            data = part.get_payload(decode=True) or b""
            attachments.append(Attachment(filename or "attachment.bin", ctype, data))
            continue
        if part.is_multipart():
            continue
        if ctype == "text/plain" and not body_text:
            body_text = part.get_content() if hasattr(part, "get_content") else \
                (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        elif ctype == "text/html" and not body_html:
            body_html = part.get_content() if hasattr(part, "get_content") else \
                (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")

    internal_date_ms = 0
    if (date_hdr := msg.get("Date")):
        try:
            from email.utils import parsedate_to_datetime
            internal_date_ms = int(parsedate_to_datetime(date_hdr).timestamp() * 1000)
        except Exception:
            pass

    synthetic_id = "eml-" + hashlib.sha256(raw).hexdigest()[:16]
    return FetchedEmail(
        message_id=synthetic_id, thread_id=synthetic_id,
        internal_date_ms=internal_date_ms, from_addr=from_addr, to_addr=to_addr,
        subject=subject, body_text=body_text, body_html=body_html,
        reply_to=reply_to, attachments=attachments, label_ids=[],
        snippet=clean_body(body_text or body_html)[:150],
    )

EMAIL_DIR = Path("tests/emails")


def discover_emails() -> list[str]:
    """Find all .eml files in tests/emails/."""
    if not EMAIL_DIR.exists():
        return []
    return sorted(p.name for p in EMAIL_DIR.iterdir() if p.suffix.lower() == ".eml")


def is_pdf(a) -> bool:
    mime = (a.mime_type or "").lower()
    name = (a.filename or "").lower()
    return mime == "application/pdf" or name.endswith(".pdf")


def is_image(a) -> bool:
    mime = (a.mime_type or "").lower()
    name = (a.filename or "").lower()
    return mime.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff"))


def sender_email(from_addr: str) -> str:
    m = re.search(r"<([^>]+)>", from_addr or "")
    return (m.group(1) if m else (from_addr or "")).strip()


def banner(s: str, ch: str = "=", w: int = 80) -> None:
    print(ch * w); print(s); print(ch * w)


# ---------------------------------------------------------------------------
# Phase A: schema introspection (used to validate planned payloads)
# ---------------------------------------------------------------------------


def fetch_module_schema(module: str) -> dict[str, Any]:
    r = zoho_client._api("GET", "/crm/v6/settings/fields", params={"module": module})
    if r.status_code >= 400:
        raise RuntimeError(f"could not fetch fields for {module}: {r.status_code} {r.text[:300]}")
    fields = r.json().get("fields", [])
    schema: dict[str, Any] = {"api_names": set(), "by_name": {}, "picklists": {}}
    for f in fields:
        api = f.get("api_name")
        schema["api_names"].add(api)
        schema["by_name"][api] = f
        if f.get("data_type") in ("picklist", "multiselectpicklist"):
            vals = []
            for v in f.get("pick_list_values") or []:
                vals.append(v.get("display_value") or v.get("actual_value"))
            schema["picklists"][api] = set(v for v in vals if v and v != "-None-")
    return schema


def validate_payload(payload: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key, value in payload.items():
        if key not in schema["api_names"]:
            issues.append(f"unknown field: {key!r}")
            continue
        # picklist sanity
        if key in schema["picklists"]:
            allowed = schema["picklists"][key]
            if isinstance(value, list):
                bad = [v for v in value if v not in allowed]
                if bad:
                    issues.append(f"{key}: {bad!r} not in allowed values "
                                  f"({sorted(allowed)[:6]}...)")
            else:
                if value not in allowed:
                    issues.append(f"{key}: {value!r} not in allowed values "
                                  f"({sorted(allowed)[:6]}...)")
        # date format
        if schema["by_name"][key].get("data_type") == "date":
            if value and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
                issues.append(f"{key}: date should be ISO YYYY-MM-DD, got {value!r}")
    return issues


def verify_vendor_id(vendor_id: str) -> str:
    """Confirm a vendor record exists at this id. Returns vendor name or '<missing>'."""
    if not vendor_id:
        return "<unset>"
    r = zoho_client._api(
        "GET", f"/crm/v6/{get_settings().zoho_module_vendors}/{vendor_id}",
        params={"fields": "id,Vendor_Name"},
    )
    if r.status_code == 200:
        rows = r.json().get("data", [])
        if rows:
            return rows[0].get("Vendor_Name") or "<no name>"
    return "<missing>"


# ---------------------------------------------------------------------------
# Phase B: build the plan
# ---------------------------------------------------------------------------


def build_plan_for_fetched(fetched: FetchedEmail, source_label: str,
                           allow_empty: bool = False) -> dict[str, Any]:
    """Build the AP_Emails plan. Works for both .eml-parsed and Gmail-fetched emails."""
    pdfs = [a for a in fetched.attachments if is_pdf(a)]
    images = [a for a in fetched.attachments if is_image(a)]
    se = sender_email(fetched.from_addr)

    plan: dict[str, Any] = {
        "filename": source_label, "from": fetched.from_addr, "sender_email": se,
        "subject": fetched.subject, "attachments": [a.filename for a in fetched.attachments],
        "skipped_reason": None, "method": None, "endpoint": None,
        "payload": None, "validation_issues": [],
        "classification": None, "parse": None, "vendor": None,
        "vendor_verified_name": None,
        "_fetched": fetched,
    }

    # substance check
    if not fetched.attachments and len(fetched.cleaned_body) < 200 and not allow_empty:
        plan["skipped_reason"] = "no attachments + body < 200 chars (would label ap-no-invoice)"
        return plan

    # Single multimodal call: full context (subject + from + body + every PDF
    # + every image) -> one JSON with routing fields AND extraction fields.
    analysis = openai_client.analyze_email(
        subject=fetched.subject,
        from_addr=fetched.from_addr,
        body_text=fetched.cleaned_body[:8000],
        pdf_attachments=pdfs,
        image_attachments=images,
    )
    # Keep `classification` and `parse` separately on the plan for the
    # existing payload builder + dryrun summary. They're slices of the same
    # JSON, not separate LLM calls.
    plan["classification"] = analysis
    plan["parse"] = analysis
    email_type = analysis.get("email_type")

    if email_type == "hauler_agreement":
        plan["skipped_reason"] = "hauler_agreement (forwarded to CS, no AP_Emails record per policy)"
        return plan

    # vendor lookup
    parse = plan["parse"] or {}
    h = parse.get("hauler") or {}
    candidate_name = h.get("name_normalized") or h.get("name_as_printed", "")
    hauler_block = {
        "address":   h.get("address") or {},
        "addresses": h.get("addresses") or [],
        "email":     h.get("email", ""),
        "emails":    h.get("emails") or [],
        "phone":     h.get("phone", ""),
        "phones":    h.get("phones") or [],
        "website":   h.get("website", ""),
    }
    plan["vendor"] = zoho_client.find_vendor(
        candidate_name=candidate_name, hauler=hauler_block, sender_email=se,
    )

    # Status policy: Error ONLY when we couldn't match the hauler ID.
    # Any other case (low confidence, missing line items, etc.) still gets
    # Auto-Processed -- AP team has the vendor link and the email open in Gmail
    # to investigate further if needed.
    matched = plan["vendor"].get("matched", False)
    status = "Auto-Processed" if matched else "Error"
    extra_tag = "PAST_DUE" if email_type == "past_due" else ("MISSING_CARD" if email_type == "missing_card" else "")
    if matched:
        rule = plan["vendor"].get("rule", "")
        diag = (f"Hauler match: CONFIRMED via {rule} (conf {plan['vendor'].get('confidence', 0):.2f})\n"
                f"Vendor: {plan['vendor'].get('name','')}")
        record_tag = f"match:{rule.lower()}" if rule else ""
    else:
        diag = plan["vendor"].get("diagnostics", "Hauler match: NOT FOUND")
        record_tag = "unmatched_vendor"

    hauler_email = fetched.hauler_email or (parse.get("hauler") or {}).get("email", "") if parse else ""
    if not hauler_email:
        hauler_email = fetched.hauler_email or se
    email_link = fetched.gmail_link  # link to the email itself
    decisions: list[str] = []
    plan["payload"] = zoho_client.ap_email_payload(
        parse=parse or None, classification=plan["classification"],
        vendor=plan["vendor"], sender_email=hauler_email,
        drive_link=email_link,
        status=status, extra_summary_tag=extra_tag,
        match_diagnostics=diag, record_tag=record_tag,
        hauler_printed_email=hauler_email,
        decisions=decisions,
    )
    plan["decisions"] = decisions
    # Persist a per-email audit trail so we can dig into wrong calls offline.
    try:
        import json as _json
        from pathlib import Path as _Path
        _Path("cache/decisions").mkdir(parents=True, exist_ok=True)
        token = source_label.replace("/", "_").replace(":", "_")
        with open(f"cache/decisions/{token}.json", "w") as f:
            _json.dump({
                "source": source_label,
                "subject": fetched.subject,
                "from": fetched.from_addr,
                "model_output": parse,
                "vendor_match": plan["vendor"],
                "decisions": decisions,
                "final_payload_keys": sorted((plan["payload"] or {}).keys()),
            }, f, indent=2, default=str)
    except Exception as exc:
        print(f"  (decisions log write failed: {exc})")
    plan["method"] = "POST"
    plan["endpoint"] = f"{get_settings().zoho_api_url}/crm/v6/{get_settings().zoho_module_ap_emails}"
    return plan


def build_plan_for_email(filename: str) -> dict[str, Any]:
    """Build plan by reading a .eml file from tests/emails/."""
    fetched = parse_eml(EMAIL_DIR / filename)
    return build_plan_for_fetched(fetched, filename)


# ---------------------------------------------------------------------------
# Phase C: report + execute
# ---------------------------------------------------------------------------


def print_plan(idx: int, total: int, plan: dict[str, Any]) -> None:
    banner(f"EMAIL {idx}/{total}  —  {plan['filename']}")
    print(f"From:        {plan['from']}")
    print(f"Sender addr: {plan['sender_email']}")
    print(f"Subject:     {plan['subject']}")
    print(f"Attachments: {plan['attachments'] or '(none)'}")

    if plan["skipped_reason"]:
        print(f"\n[SKIP] {plan['skipped_reason']}")
        return

    cls = plan["classification"] or {}
    print(f"\nClassify: type={cls.get('email_type')!r} urgent={cls.get('is_urgent')} "
          f"sender_type={cls.get('sender_type')!r}")
    print(f"  summary: {cls.get('summary','')[:200]}")

    if plan["parse"]:
        h = (plan["parse"].get("hauler") or {})
        addr = h.get("address") or {}
        print(f"\nParse: hauler={h.get('name_as_printed')!r}")
        print(f"  address: {addr.get('city')!r} {addr.get('state')!r} {addr.get('zip')!r}")
        print(f"  email/phone/web: {h.get('email')!r} / {h.get('phone')!r} / {h.get('website')!r}")
        print(f"  invoice#={(plan['parse'].get('vendor_invoice_number') or {}).get('value')!r}  "
              f"total={(plan['parse'].get('total_amount') or {}).get('value')}  "
              f"lines={len(plan['parse'].get('line_items') or [])}")

    v = plan["vendor"] or {}
    print(f"\nVendor match: {'CONFIRMED via ' + str(v.get('rule')) if v.get('matched') else 'NOT FOUND'}")
    if v.get("matched"):
        print(f"  vendor_id={v['id']}  name={v.get('name')!r}  conf={v.get('confidence', 0):.2f}")
    else:
        print(f"  best guess: {v.get('best_guess')!r}  closeness={v.get('closeness', 0)}")

    print(f"\nPlanned Zoho call:")
    print(f"  {plan['method']} {plan['endpoint']}")
    print(f"  Authorization: Zoho-oauthtoken <redacted>")
    print(f"  Body: data: [payload]  -- payload size {len(json.dumps(plan['payload']))} bytes")
    print(f"  Payload keys ({len(plan['payload'])}):")
    for k, val in plan["payload"].items():
        disp = val if isinstance(val, (int, float, bool)) else str(val)
        if isinstance(disp, str) and len(disp) > 90:
            disp = disp[:87] + "..."
        print(f"    {k:30s} = {disp!r}" if not isinstance(val, list) else f"    {k:30s} = {val!r}")

    if plan["validation_issues"]:
        print(f"\n[VALIDATION ISSUES]")
        for it in plan["validation_issues"]:
            print(f"  - {it}")
    else:
        print(f"\n[VALIDATION OK]")

    print(f"\nVendor lookup pre-flight: Hauler_Name id={plan['payload'].get('Hauler_Name','<unset>')!r} "
          f"-> {plan.get('vendor_verified_name')!r}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true",
                    help="after confirming, actually POST each plan to Zoho")
    ap.add_argument("--gmail", type=int, default=0, metavar="N",
                    help="Fetch N fresh emails directly from Gmail instead of reading "
                         ".eml files. Skips emails whose Hauler_Invoice_Number already "
                         "exists in AP_Emails (dedup).")
    ap.add_argument("--query", default="newer_than:7d",
                    help="Gmail search query (used with --gmail). Default: newer_than:7d")
    ap.add_argument("--ids", default="",
                    help="Comma-separated Gmail API message IDs to process (overrides --gmail/--query).")
    ap.add_argument("--allow-empty", action="store_true",
                    help="Process emails even if no attachments + body < 200 chars.")
    args = ap.parse_args()

    settings = get_settings()
    banner("AP INBOX AUTOMATION — DRY-RUN BREAKPOINT")
    print(f"Zoho API:   {settings.zoho_api_url}")
    print(f"Module:     {settings.zoho_module_ap_emails}")
    print(f"Mode:       {'EXECUTE after confirmation' if args.execute else 'DRY-RUN (no writes)'}")
    print()

    # Pre-flight: verify auth + module schema
    print("Pre-flight checks:")
    try:
        token = zoho_client._refresh_access_token()
        print(f"  [OK]  Zoho auth refresh -> token ...{token[-8:]}")
    except Exception as exc:
        print(f"  [FAIL] Zoho auth refresh failed: {exc}")
        return 1
    try:
        schema = fetch_module_schema(settings.zoho_module_ap_emails)
        print(f"  [OK]  AP_Emails schema fetched -- {len(schema['api_names'])} fields, "
              f"{len(schema['picklists'])} picklists")
    except Exception as exc:
        print(f"  [FAIL] schema fetch failed: {exc}")
        return 1
    print()

    # Phase B: build all plans
    banner("BUILDING PER-EMAIL PLANS (classify + parse + match + payload)")
    plans: list[dict[str, Any]] = []
    t0 = time.time()

    if args.ids or args.gmail:
        # GMAIL MODE: fetch messages directly via API
        from src import google_clients
        if args.ids:
            mids = [m.strip() for m in args.ids.split(",") if m.strip()]
            print(f"Processing {len(mids)} explicit message id(s) from --ids\n")
        else:
            print(f"Fetching {args.gmail} message(s) from Gmail (query: {args.query!r})...")
            mids = google_clients.list_message_ids(args.query, max_results=args.gmail)
            if not mids:
                print(f"No messages match the query."); return 0
            print(f"Got {len(mids)} message id(s)\n")
        for i, mid in enumerate(mids, 1):
            print(f"[{i}/{len(mids)}] fetching id={mid}...")
            fetched = google_clients.fetch_email(mid)
            plan = build_plan_for_fetched(fetched, f"gmail:{mid}", allow_empty=args.allow_empty)
            if plan.get("payload"):
                # dedup check by invoice number
                inv = plan["payload"].get("Hauler_Invoice_Number")
                existing = zoho_client.search_ap_email_by_invoice_number(inv) if inv else None
                if existing:
                    plan["skipped_reason"] = f"duplicate -- AP_Emails {existing} already has Hauler_Invoice_Number={inv}"
                    plan["payload"] = None
                else:
                    plan["validation_issues"] = validate_payload(plan["payload"], schema)
                    hid = plan["payload"].get("Hauler_Name")
                    plan["vendor_verified_name"] = verify_vendor_id(hid) if hid else "<unset>"
            plans.append(plan)
    else:
        # .EML MODE: read files from tests/emails/
        emails = discover_emails()
        if not emails:
            print(f"No .eml files found in {EMAIL_DIR}/. Drop emails there and re-run, "
                  f"or use --gmail N to fetch from Gmail.")
            return 0
        print(f"Found {len(emails)} .eml file(s) in {EMAIL_DIR}/\n")
        for i, fname in enumerate(emails, 1):
            print(f"[{i}/{len(emails)}] {fname[:70]}...")
            plan = build_plan_for_email(fname)
            if plan.get("payload"):
                plan["validation_issues"] = validate_payload(plan["payload"], schema)
                hid = plan["payload"].get("Hauler_Name")
                plan["vendor_verified_name"] = verify_vendor_id(hid) if hid else "<unset>"
            plans.append(plan)
    print(f"  -- planning took {time.time()-t0:.1f}s\n")

    # Per-email reports
    for i, plan in enumerate(plans, 1):
        print_plan(i, len(plans), plan)
        print()

    # Summary
    banner("BREAKPOINT SUMMARY")
    print(f"{'#':<3} {'File':<55} {'Plan':<14} {'Match':<24} {'Rule':<22} {'Vendor lookup':<22}")
    print("-" * 145)
    total_planned = 0
    issues_count = 0
    for i, p in enumerate(plans, 1):
        f = p["filename"][:54]
        if p["skipped_reason"]:
            print(f"{i:<3} {f:<55} {'SKIP':<14} {'-':<24} {'-':<22} {'-':<22}")
            continue
        v = p["vendor"] or {}
        match_state = "CONFIRMED" if v.get("matched") else "Unknown Hauler"
        rule = v.get("rule") or "-"
        verify = (p["vendor_verified_name"] or "<unset>")[:21]
        plan_kind = "POST AP_Emails"
        if p["validation_issues"]:
            plan_kind += " [ISSUES]"
            issues_count += 1
        total_planned += 1
        print(f"{i:<3} {f:<55} {plan_kind:<14} {match_state[:24]:<24} {rule[:22]:<22} {verify:<22}")
    print()
    print(f"Total planned POSTs : {total_planned}")
    print(f"Plans with issues   : {issues_count}")
    print(f"AP_Emails endpoint  : {settings.zoho_api_url}/crm/v6/{settings.zoho_module_ap_emails}")
    print()

    if not args.execute:
        print(">>> DRY-RUN COMPLETE. Re-run with --execute to actually POST these records.")
        return 0

    # Confirm
    if issues_count:
        print("ABORTING: there are validation issues. Fix them before executing.")
        return 1
    reply = input(">>> Proceed to live POSTs? Type 'go' to confirm: ").strip().lower()
    if reply != "go":
        print("Aborted by user.")
        return 0

    # Phase D: execute
    banner("EXECUTING LIVE POSTS")
    succeeded, failed = 0, 0
    for i, p in enumerate(plans, 1):
        if p["skipped_reason"] or not p.get("payload"):
            continue
        try:
            rid = zoho_client.create_record(settings.zoho_module_ap_emails, p["payload"])
            print(f"  [{i}] OK  id={rid}  ({p['filename']})")
            succeeded += 1
            # Attach the original PDF / images to the record
            fetched = p.get("_fetched") or parse_eml(EMAIL_DIR / p["filename"])
            for att in fetched.attachments:
                mime = (att.mime_type or "").lower()
                name = (att.filename or "").lower()
                if not (mime == "application/pdf" or name.endswith(".pdf")
                        or mime.startswith("image/")):
                    continue
                aid = zoho_client.attach_file(
                    settings.zoho_module_ap_emails, rid,
                    att.filename, att.mime_type or "application/pdf", att.data,
                )
                print(f"        attached {att.filename!r} -> {aid}")

            # Spec §4 Stage 4: create Hauler_Payments record for actionable triggers.
            cls = p.get("classification") or {}
            email_type = cls.get("email_type")
            is_urgent = bool(cls.get("is_urgent"))
            sender_type = cls.get("sender_type")
            should_hp = (
                (email_type == "missing_card") or
                (email_type == "past_due" and (is_urgent or sender_type == "real_person")) or
                (email_type == "invoice" and is_urgent)
            )
            if should_hp and p["payload"].get("Hauler_Name"):
                # Fetch back the AP_Emails Name for the link (e.g. "APE-0098").
                ap_name = None
                try:
                    nr = zoho_client._api("GET", f"/crm/v6/AP_Emails/{rid}", params={"fields": "Name"})
                    if nr.status_code == 200:
                        ap_name = (nr.json().get("data") or [{}])[0].get("Name")
                except Exception:
                    pass
                hp_id = zoho_client.create_hauler_payment(
                    hauler_vendor_id=p["payload"]["Hauler_Name"],
                    invoice_number=p["payload"].get("Hauler_Invoice_Number"),
                    ap_email_record_name=ap_name,
                    amount=p["payload"].get("Amount_Due"),
                    priority=zoho_client.hauler_payments_priority(email_type, is_urgent),
                    source=zoho_client.hauler_payments_source(is_urgent),
                    email_content=fetched.cleaned_body[:8000],
                )
                print(f"        Hauler_Payments record created: {hp_id} (trigger: "
                      f"{email_type}{' + urgent' if is_urgent else ''}"
                      f"{' + real_person' if sender_type == 'real_person' else ''})")
        except Exception as exc:
            print(f"  [{i}] FAIL  {exc}  ({p['filename']})")
            failed += 1
    print(f"\nResults: {succeeded} created, {failed} failed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
