#!/usr/bin/env python3
"""Walk all Zoho Vendors and write a local index JSON for fast lookup.

Run nightly via cron, or on-demand:
    primedump-env/bin/python scripts/build_vendor_index.py
    primedump-env/bin/python scripts/build_vendor_index.py --output cache/vendor_index.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import zoho_client
from src.vendor_index import normalize_street

VENDOR_FIELDS = (
    "id,Vendor_Name,Street,City,State,Zip_Code,Country,"
    "Email,Email_2,Email_3,Email_4,"
    "Phone,Phone_2,Phone_3,"
    "Website,Vendor_Active_Unchecked_is_innactive,Do_not_use"
)

GENERIC_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com",
    "icloud.com", "msn.com", "comcast.net", "verizon.net", "sbcglobal.net",
    "me.com", "live.com", "mac.com", "att.net", "cox.net",
}


def normalize_domain(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    return s.split("/")[0].strip()


def normalize_zip(z: str) -> str:
    return (z or "").strip()[:5]


def normalize_digits(s: str) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def fetch_all_vendors() -> list[dict]:
    """Cursor-paginated fetch using Zoho's page_token (handles >2000 records)."""
    out: list[dict] = []
    page_token: str | None = None
    page_num = 0
    while True:
        page_num += 1
        params: dict = {"fields": VENDOR_FIELDS, "per_page": 200}
        if page_token:
            params["page_token"] = page_token
        r = zoho_client._api("GET", "/crm/v6/Vendors", params=params)
        if r.status_code != 200:
            print(f"  page {page_num}: error {r.status_code} {r.text[:200]}", file=sys.stderr)
            break
        body = r.json()
        data = body.get("data", []) or []
        if not data:
            break
        out.extend(data)
        info = body.get("info", {}) or {}
        next_token = info.get("next_page_token")
        print(f"  page {page_num}: +{len(data)} (total {len(out)})  more={info.get('more_records')}")
        if not info.get("more_records") or not next_token:
            break
        page_token = next_token
    return out


def build_index(vendors: list[dict]) -> dict:
    index: dict = {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "count": 0,
        "by_email":      defaultdict(list),
        "by_phone":      defaultdict(list),
        "by_domain":     defaultdict(list),
        "by_zip":        defaultdict(list),
        "by_state_city": defaultdict(list),
        "by_street_zip": defaultdict(list),
        "vendors": {},
    }
    skipped = 0
    for v in vendors:
        vid = v.get("id")
        if not vid:
            continue
        if v.get("Do_not_use"):
            skipped += 1
            continue
        name = (v.get("Vendor_Name") or "").strip()
        street = (v.get("Street") or "").strip()
        city = (v.get("City") or "").strip()
        state = (v.get("State") or "").strip().upper()
        # State sometimes has full name; coerce common ones to 2-letter
        if len(state) > 2:
            STATE_2 = {"CALIFORNIA":"CA","TEXAS":"TX","FLORIDA":"FL","NEW YORK":"NY",
                       "ILLINOIS":"IL","PENNSYLVANIA":"PA","OHIO":"OH","GEORGIA":"GA",
                       "NORTH CAROLINA":"NC","MICHIGAN":"MI","NEW JERSEY":"NJ",
                       "VIRGINIA":"VA","WASHINGTON":"WA","ARIZONA":"AZ","MASSACHUSETTS":"MA",
                       "TENNESSEE":"TN","INDIANA":"IN","MISSOURI":"MO","MARYLAND":"MD",
                       "WISCONSIN":"WI","COLORADO":"CO","MINNESOTA":"MN","SOUTH CAROLINA":"SC",
                       "ALABAMA":"AL","LOUISIANA":"LA","KENTUCKY":"KY","OREGON":"OR",
                       "OKLAHOMA":"OK","CONNECTICUT":"CT","UTAH":"UT","IOWA":"IA",
                       "NEVADA":"NV","ARKANSAS":"AR","MISSISSIPPI":"MS","KANSAS":"KS",
                       "NEW MEXICO":"NM","NEBRASKA":"NE","WEST VIRGINIA":"WV",
                       "IDAHO":"ID","HAWAII":"HI","NEW HAMPSHIRE":"NH","MAINE":"ME",
                       "MONTANA":"MT","RHODE ISLAND":"RI","DELAWARE":"DE","SOUTH DAKOTA":"SD",
                       "NORTH DAKOTA":"ND","ALASKA":"AK","DISTRICT OF COLUMBIA":"DC",
                       "VERMONT":"VT","WYOMING":"WY"}
            state = STATE_2.get(state, state[:2])
        zip_code = normalize_zip(v.get("Zip_Code"))
        street_norm = normalize_street(street)

        emails = []
        for k in ("Email", "Email_2", "Email_3", "Email_4"):
            e = (v.get(k) or "").strip().lower()
            if e and "@" in e:
                emails.append(e)
        phones = []
        for k in ("Phone", "Phone_2", "Phone_3"):
            p = normalize_digits(v.get(k))
            if p:
                phones.append(p)
        website = normalize_domain(v.get("Website", ""))

        compact = {
            "id": vid,
            "name": name,
            "street": street,
            "street_norm": street_norm,
            "city": city,
            "state": state,
            "zip": zip_code,
            "emails": emails,
            "phones": phones,
            "website": website,
        }
        index["vendors"][vid] = compact

        # Build lookup indexes
        for e in emails:
            index["by_email"][e].append(vid)
            dom = e.split("@", 1)[1] if "@" in e else ""
            if dom and dom not in GENERIC_EMAIL_DOMAINS:
                index["by_domain"][dom].append(vid)
        for p in phones:
            if len(p) >= 7:  # ignore too-short
                index["by_phone"][p].append(vid)
        if website and website not in GENERIC_EMAIL_DOMAINS:
            index["by_domain"][website].append(vid)
        if zip_code:
            index["by_zip"][zip_code].append(vid)
        if state and city:
            index["by_state_city"][f"{state}|{city.upper()}"].append(vid)
        if street_norm and zip_code:
            index["by_street_zip"][f"{street_norm}|{zip_code}"].append(vid)

    # Dedupe list values
    for key in ("by_email", "by_phone", "by_domain", "by_zip", "by_state_city", "by_street_zip"):
        index[key] = {k: sorted(set(v)) for k, v in index[key].items()}

    index["count"] = len(index["vendors"])
    index["skipped_do_not_use"] = skipped
    return index


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default="cache/vendor_index.json")
    args = ap.parse_args()

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    print("Fetching all Vendors from Zoho...")
    vendors = fetch_all_vendors()
    print(f"  fetched {len(vendors)} vendor records in {time.time()-t0:.1f}s")

    print("Building index...")
    idx = build_index(vendors)

    print(f"  vendors indexed: {idx['count']}  (skipped Do_not_use: {idx['skipped_do_not_use']})")
    print(f"  by_email entries:      {len(idx['by_email'])}")
    print(f"  by_phone entries:      {len(idx['by_phone'])}")
    print(f"  by_domain entries:     {len(idx['by_domain'])}")
    print(f"  by_zip entries:        {len(idx['by_zip'])}")
    print(f"  by_state_city entries: {len(idx['by_state_city'])}")
    print(f"  by_street_zip entries: {len(idx['by_street_zip'])}")

    out.write_text(json.dumps(idx, separators=(",", ":")))
    size_kb = out.stat().st_size / 1024
    print(f"\nWrote {out}  ({size_kb:.1f} KB)")
    print(f"Total time: {time.time()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
