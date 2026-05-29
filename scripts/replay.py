#!/usr/bin/env python3
"""Reprocess a single Gmail message_id end-to-end.

Usage:
    primedump-env/bin/python scripts/replay.py <gmail_message_id>
    primedump-env/bin/python scripts/replay.py <gmail_message_id> --dry-run
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("message_id")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if args.dry_run:
        _replay_dry(args.message_id)
    else:
        from src import pipeline
        pipeline.process(args.message_id)
        print(f"\nDONE: {args.message_id} replayed live.")
    return 0


def _replay_dry(message_id: str) -> None:
    from src import google_clients, pipeline

    fetched = google_clients.fetch_email(message_id)
    print(f"Fetched {message_id}. subject={fetched.subject!r} attachments={len(fetched.attachments)}")

    captured: list[dict] = []
    def record(name):
        def _fn(*a, **kw):
            captured.append({"call": name, "args": list(a), "kwargs": kw})
            return "STUB-ID" if name.startswith("zoho.") else None
        return _fn

    with mock.patch("src.google_clients.apply_labels", side_effect=record("gmail.apply_labels")), \
         mock.patch("src.google_clients.forward", side_effect=record("gmail.forward")), \
         mock.patch("src.google_clients.drive_upload", side_effect=record("drive.upload")), \
         mock.patch("src.zoho_client.create_record", side_effect=record("zoho.create_record")), \
         mock.patch("src.zoho_client.apply_tags", side_effect=record("zoho.apply_tags")), \
         mock.patch("src.zoho_client.create_hauler_payment", side_effect=record("zoho.create_hauler_payment")), \
         mock.patch("src.zoho_client.fire_blueprint", side_effect=record("zoho.fire_blueprint")), \
         mock.patch("src.db.save_classification", side_effect=record("db.save_classification")), \
         mock.patch("src.db.save_parse", side_effect=record("db.save_parse")), \
         mock.patch("src.db.mark_done", side_effect=record("db.mark_done")):
        pipeline.process_email_object(fetched)

    print(f"\n--- Captured {len(captured)} side-effects ---")
    for c in captured:
        try:
            print(json.dumps(c, default=str)[:1000])
        except Exception:
            print(repr(c)[:1000])


if __name__ == "__main__":
    sys.exit(main())
