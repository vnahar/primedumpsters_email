#!/usr/bin/env python3
"""Run pipeline against .eml fixtures and diff outputs vs a YAML manifest.

Side-effecting clients (gmail, drive, openai parse/classify, zoho, db) are
monkeypatched. Classify/parse stay live by default; pass --stub-llm to use
manifest-provided JSON.

Usage:
    primedump-env/bin/python scripts/verify.py tests/manifest.yaml [-v] [--stub-llm]
"""
from __future__ import annotations

import argparse
import email
import hashlib
import json
import sys
from email import policy
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import yaml  # type: ignore
except ImportError:
    print("install pyyaml: primedump-env/bin/pip install pyyaml", file=sys.stderr)
    sys.exit(1)


def parse_eml(path: Path):
    """Parse a .eml into a FetchedEmail (same shape as gmail_client.fetch_email)."""
    from src.google_clients import Attachment, FetchedEmail, clean_body

    raw = path.read_bytes()
    msg: EmailMessage = email.message_from_bytes(raw, policy=policy.default)  # type: ignore[assignment]
    subject = (msg.get("Subject") or "").strip()
    from_addr = (msg.get("From") or "").strip()
    to_addr = (msg.get("To") or "").strip()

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
    reply_to = (msg.get("Reply-To") or "").strip()

    return FetchedEmail(
        message_id=synthetic_id, thread_id=synthetic_id,
        internal_date_ms=internal_date_ms, from_addr=from_addr, to_addr=to_addr,
        subject=subject, body_text=body_text, body_html=body_html,
        reply_to=reply_to, attachments=attachments, label_ids=[],
        snippet=clean_body(body_text or body_html)[:150],
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--fixtures-dir", default="tests/emails")
    ap.add_argument("--stub-llm", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    args = ap.parse_args()

    manifest = yaml.safe_load(Path(args.manifest).read_text()) or []
    fixtures_dir = Path(args.fixtures_dir)

    passed: list[str] = []
    failed: list[tuple[str, list[str]]] = []
    for entry in manifest:
        name = entry.get("file", "<unnamed>")
        eml_path = fixtures_dir / name
        if not eml_path.exists():
            failed.append((name, [f"fixture not found at {eml_path}"]))
            continue
        diffs = _run_one(eml_path, entry, stub_llm=args.stub_llm, verbose=args.verbose)
        (passed if not diffs else failed.append((name, diffs))) if diffs else passed.append(name)

    print(f"\nPASS: {len(passed)}")
    for n in passed:
        print(f"  ✓ {n}")
    print(f"FAIL: {len(failed)}")
    for n, diffs in failed:
        print(f"  ✗ {n}")
        for d in diffs:
            print(f"      - {d}")
    return 0 if not failed else 1


def _run_one(eml_path: Path, entry: dict[str, Any], *, stub_llm: bool, verbose: bool) -> list[str]:
    from src import pipeline, google_clients

    fetched = parse_eml(eml_path)
    cap = _Captures()

    patches = [
        mock.patch("src.google_clients.apply_labels", side_effect=cap.labels),
        mock.patch("src.google_clients.forward", side_effect=cap.forward),
        mock.patch("src.google_clients.ensure_labels", return_value={n: n for n in google_clients.LABEL_NAMES}),
        mock.patch("src.google_clients.label_id", side_effect=lambda n: n),
        mock.patch("src.google_clients.drive_upload", side_effect=cap.drive_upload),
        mock.patch("src.zoho_client.create_record", side_effect=cap.zoho_create),
        mock.patch("src.zoho_client.apply_tags", side_effect=cap.zoho_tag),
        mock.patch("src.zoho_client.create_hauler_payment", side_effect=cap.zoho_hauler_payment),
        mock.patch("src.zoho_client.search_hauler_invoice", return_value=None),
        mock.patch("src.zoho_client.search_credit_memo", return_value=None),
        mock.patch("src.zoho_client.find_hauler_invoice_by_number", return_value=None),
        mock.patch("src.zoho_client.find_vendor",
                   return_value=entry.get("stub_vendor",
                                          {"id": "STUB-V1", "name": "Stub Vendor", "matched": True, "score": 1.0})),
        mock.patch("src.db.save_classification", side_effect=cap.save_classification),
        mock.patch("src.db.save_parse", side_effect=cap.save_parse),
        mock.patch("src.db.mark_done", side_effect=lambda *_: None),
    ]
    if stub_llm:
        patches += [
            mock.patch("src.openai_client.classify_email",
                       return_value=entry.get("stub_classification", {})),
            mock.patch("src.openai_client.parse_document",
                       return_value=entry.get("stub_parse", {})),
        ]

    with _all_patches(patches):
        try:
            pipeline.process_email_object(fetched)
        except Exception as exc:
            return [f"pipeline raised {type(exc).__name__}: {exc}"]

    if verbose:
        print(f"\n--- {eml_path.name} captures ---")
        print(json.dumps(cap.summary(), indent=2, default=str))

    return _diff(entry.get("expect", {}), cap)


def _diff(expect: dict[str, Any], cap: "_Captures") -> list[str]:
    diffs: list[str] = []
    cls = cap.last_classification or {}
    parse = cap.last_parse or {}

    def check(key: str, actual: Any) -> None:
        if key in expect and expect[key] != actual:
            diffs.append(f"{key}: expected {expect[key]!r}, got {actual!r}")

    check("email_type", cls.get("email_type"))
    check("sender_type", cls.get("sender_type"))
    check("is_urgent", bool(cls.get("is_urgent")))
    check("document_type", parse.get("document_type"))
    check("service_type", parse.get("service_type"))

    if "line_item_count" in expect:
        actual = len(parse.get("line_items") or [])
        if actual != expect["line_item_count"]:
            diffs.append(f"line_item_count: expected {expect['line_item_count']}, got {actual}")
    if "line_item_types" in expect:
        actual = [li.get("description_normalized") for li in (parse.get("line_items") or [])]
        if sorted(actual) != sorted(expect["line_item_types"]):
            diffs.append(f"line_item_types: expected {expect['line_item_types']}, got {actual}")
    if "overage" in expect:
        actual = any(li.get("is_overage") for li in (parse.get("line_items") or []))
        if actual != expect["overage"]:
            diffs.append(f"overage: expected {expect['overage']}, got {actual}")
    if "labels" in expect:
        missing = set(expect["labels"]) - set(cap.applied_labels)
        extra = set(cap.applied_labels) - set(expect["labels"])
        if missing: diffs.append(f"labels missing: {sorted(missing)}")
        if extra:   diffs.append(f"labels unexpected: {sorted(extra)}")
    if "zoho_creates" in expect:
        actual = [{k: v for k, v in c.items() if k in ("module", "line_item_type")} for c in cap.zoho_creates]
        if not _matches_subset(expect["zoho_creates"], actual):
            diffs.append(f"zoho_creates: expected {expect['zoho_creates']}, got {actual}")
    if "hauler_payment_record" in expect:
        actual = bool(cap.hauler_payment_id)
        if actual != expect["hauler_payment_record"]:
            diffs.append(f"hauler_payment_record: expected {expect['hauler_payment_record']}, got {actual}")
    return diffs


def _matches_subset(expected: list[dict[str, Any]], actual: list[dict[str, Any]]) -> bool:
    if len(expected) != len(actual):
        return False
    pool = list(actual)
    for e in expected:
        for i, a in enumerate(pool):
            if all(a.get(k) == v for k, v in e.items()):
                pool.pop(i); break
        else:
            return False
    return True


class _Captures:
    def __init__(self) -> None:
        self.applied_labels: list[str] = []
        self.forwards: list[dict[str, Any]] = []
        self.drive_uploads: list[dict[str, Any]] = []
        self.zoho_creates: list[dict[str, Any]] = []
        self.zoho_tags: list[dict[str, Any]] = []
        self.hauler_payment_id: str | None = None
        self.last_classification: dict[str, Any] | None = None
        self.last_parse: dict[str, Any] | None = None
        self._next_id = 1

    def _id(self, prefix: str) -> str:
        i = self._next_id
        self._next_id += 1
        return f"{prefix}-{i:03d}"

    def labels(self, message_id, names):
        self.applied_labels.extend(names)

    def forward(self, message, to, note=""):
        self.forwards.append({"to": to, "subject": message.subject})

    def drive_upload(self, *, parent_folder_id, filename, mime_type, data):
        self.drive_uploads.append({"folder": parent_folder_id, "filename": filename, "bytes": len(data)})
        return f"https://drive.local/stub/{self._id('drive')}"

    def zoho_create(self, module, fields):
        rid = self._id("ZH")
        self.zoho_creates.append({
            "module": module, "id": rid,
            "line_item_type": fields.get("Line_Item_Type") or fields.get("Invoice_Number"),
            "fields": fields,
        })
        return rid

    def zoho_tag(self, module, record_id, tags):
        for t in tags:
            self.zoho_tags.append({"module": module, "record_id": record_id, "tag": t})

    def zoho_hauler_payment(self, **kw):
        rid = self._id("HP")
        self.hauler_payment_id = rid
        self.zoho_creates.append({"module": "Hauler_Payments", "id": rid, **kw})
        return rid

    def save_classification(self, message_id, data, summary):
        self.last_classification = data

    def save_parse(self, message_id, data, drive_link):
        self.last_parse = data

    def summary(self) -> dict[str, Any]:
        return {
            "labels": self.applied_labels,
            "drive_uploads": self.drive_uploads,
            "zoho_creates": [{k: v for k, v in c.items() if k != "fields"} for c in self.zoho_creates],
            "zoho_tags": self.zoho_tags,
            "hauler_payment_id": self.hauler_payment_id,
            "classification": self.last_classification,
            "parse_doc_type": (self.last_parse or {}).get("document_type"),
        }


def _all_patches(patches):
    from contextlib import ExitStack
    stack = ExitStack()
    for p in patches:
        stack.enter_context(p)
    return stack


if __name__ == "__main__":
    sys.exit(main())
