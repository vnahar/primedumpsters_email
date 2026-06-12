"""Local Zoho Vendors index — fast lookup + multi-location-aware matching.

Built by scripts/build_vendor_index.py. Loaded lazily by zoho_client.find_vendor.

The index is structured to support multi-location haulers correctly: when an
identifier (email, phone, domain) matches multiple Vendor records, the matcher
picks the one whose address is closest to the invoice's address.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from rapidfuzz import fuzz

INDEX_PATH = Path("cache/vendor_index.json")
STALE_AFTER_SECONDS = 24 * 3600  # 24 hours
_cached_index: dict | None = None
_cached_at: float = 0.0


# --- Normalizers (shared with the index builder) ---------------------------

_STREET_SUFFIX_RE = re.compile(
    r"\s+(suite|ste|unit|apt|bldg|building|fl|floor|#)\s*\S+\s*$",
    re.IGNORECASE,
)
_STREET_TYPES = {
    "street": "st", "str": "st", "avenue": "ave", "boulevard": "blvd",
    "road": "rd", "drive": "dr", "lane": "ln", "court": "ct", "place": "pl",
    "parkway": "pkwy", "highway": "hwy", "circle": "cir", "terrace": "ter",
    "way": "way", "trail": "trl", "square": "sq",
}
_STREET_DIRS = {
    "east": "e", "west": "w", "north": "n", "south": "s",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
_NUMBER_WORDS = {
    "first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th",
    "fifth": "5th", "sixth": "6th", "seventh": "7th", "eighth": "8th",
    "ninth": "9th", "tenth": "10th",
}


def normalize_street(s: str) -> str:
    if not s:
        return ""
    s = s.lower().strip()
    # strip "Suite 100", "Ste 2", "Unit B", etc.
    s = _STREET_SUFFIX_RE.sub("", s)
    # standardize street types + directions
    def _word_sub(d):
        def fn(m):
            return d.get(m.group(0), m.group(0))
        return fn
    s = re.sub(r"\b\w+\b", _word_sub({**_STREET_TYPES, **_STREET_DIRS, **_NUMBER_WORDS}), s)
    # strip punctuation, collapse whitespace
    s = re.sub(r"[.,]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def normalize_zip(z: str | None) -> str:
    return (z or "").strip()[:5]


def normalize_digits(s: str | None) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def normalize_domain(s: str | None) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    return s.split("/")[0].strip()


# --- Loader ---------------------------------------------------------------


def load_index(path: Path = INDEX_PATH) -> dict | None:
    """Load the index. Returns None if missing or unreadable."""
    global _cached_index, _cached_at
    if _cached_index is not None and (time.time() - _cached_at) < 300:
        return _cached_index
    if not path.exists():
        return None
    try:
        _cached_index = json.loads(path.read_text())
        _cached_at = time.time()
        return _cached_index
    except Exception:
        return None


def index_age_seconds(path: Path = INDEX_PATH) -> float | None:
    if not path.exists():
        return None
    return time.time() - path.stat().st_mtime


def is_index_stale(path: Path = INDEX_PATH) -> bool:
    age = index_age_seconds(path)
    return age is None or age > STALE_AFTER_SECONDS


# --- Address proximity scoring -------------------------------------------


def address_distance(inv: dict, vendor: dict) -> tuple[int, str]:
    """Distance score 0 (best) to 4 (worst) between an invoice address and a
    vendor record. Returns (distance, reason)."""
    i_zip = normalize_zip(inv.get("zip"))
    i_state = (inv.get("state") or "").strip().upper()
    i_city = (inv.get("city") or "").strip().lower()
    i_street = normalize_street(inv.get("street") or "")

    v_zip = normalize_zip(vendor.get("zip"))
    v_state = (vendor.get("state") or "").strip().upper()
    v_city = (vendor.get("city") or "").strip().lower()
    v_street = vendor.get("street_norm") or normalize_street(vendor.get("street", ""))

    # Street + zip = essentially proof of identity
    if i_street and v_street and i_zip and v_zip:
        if i_street == v_street and i_zip == v_zip:
            return (0, "street+zip exact")
        if fuzz.ratio(i_street, v_street) >= 90 and i_zip == v_zip:
            return (0, "street+zip near")
    if i_zip and v_zip and i_zip == v_zip:
        return (1, "zip exact")
    if i_state and v_state and i_state == v_state and i_city and v_city:
        if fuzz.partial_ratio(i_city, v_city) >= 85:
            return (2, "state+city")
    if i_zip and v_zip and i_zip[:3] == v_zip[:3]:
        return (3, "zip3 prefix")
    if i_zip and v_zip and i_zip[:2] == v_zip[:2]:
        return (4, "zip2 prefix")
    if i_state and v_state and i_state == v_state:
        return (5, "state only")
    return (9, "no overlap")


def _closest_vendor(
    vendor_ids: list[str], invoice_addresses: list[dict], index: dict
) -> tuple[str | None, dict | None, str]:
    """Among a candidate list (all sharing an identifier), pick the vendor
    whose address is closest to any of the invoice's addresses."""
    if not vendor_ids:
        return None, None, ""
    if len(vendor_ids) == 1:
        vid = vendor_ids[0]
        return vid, index["vendors"].get(vid), "only candidate"

    best_vid, best_dist, best_reason = None, 99, ""
    for vid in vendor_ids:
        vrec = index["vendors"].get(vid)
        if not vrec:
            continue
        for inv_addr in (invoice_addresses or [{}]):
            d, reason = address_distance(inv_addr, vrec)
            if d < best_dist:
                best_dist, best_vid, best_reason = d, vid, reason
    return best_vid, index["vendors"].get(best_vid) if best_vid else None, best_reason


# --- Tier-rule matcher (over the index) -----------------------------------


def match_via_index(
    *, candidate_name: str, emails: list[str], phones: list[str],
    addresses: list[dict], website: str = "",
    index: dict | None = None,
) -> dict | None:
    """Tier-rule lookup against the prebuilt index. Returns a vendor dict
    {id, name, rule, confidence, components, vendor_address, ...} or None."""
    index = index if index is not None else load_index()
    if not index:
        return None

    # Normalize inputs
    norm_emails = [e.strip().lower() for e in (emails or []) if "@" in e]
    norm_phones = [normalize_digits(p) for p in (phones or [])]
    norm_phones = [p for p in norm_phones if len(p) >= 7]
    norm_website = normalize_domain(website)
    norm_domains = {e.split("@", 1)[1] for e in norm_emails}
    if norm_website:
        norm_domains.add(norm_website)

    # Tier 1: any email exact match
    email_hit_ids: list[str] = []
    for e in norm_emails:
        email_hit_ids.extend(index.get("by_email", {}).get(e, []))
    email_hit_ids = sorted(set(email_hit_ids))
    if email_hit_ids:
        vid, vrec, why = _closest_vendor(email_hit_ids, addresses, index)
        if vid:
            return _result(vid, vrec, "EMAIL_EXACT", 0.99,
                           {"matched_via": f"email; tiebreak: {why}",
                            "candidate_count": len(email_hit_ids)})

    # Tier 2: any phone exact match
    phone_hit_ids: list[str] = []
    for p in norm_phones:
        phone_hit_ids.extend(index.get("by_phone", {}).get(p, []))
    phone_hit_ids = sorted(set(phone_hit_ids))
    if phone_hit_ids:
        vid, vrec, why = _closest_vendor(phone_hit_ids, addresses, index)
        if vid:
            return _result(vid, vrec, "PHONE_EXACT", 0.97,
                           {"matched_via": f"phone; tiebreak: {why}",
                            "candidate_count": len(phone_hit_ids)})

    # Tier 3: street + zip exact (proof of identity)
    for inv in (addresses or []):
        i_street = normalize_street(inv.get("street") or "")
        i_zip = normalize_zip(inv.get("zip"))
        if i_street and i_zip:
            key = f"{i_street}|{i_zip}"
            ids = index.get("by_street_zip", {}).get(key, [])
            if ids:
                vid = ids[0]
                vrec = index["vendors"].get(vid)
                return _result(vid, vrec, "STREET_ZIP_EXACT", 0.97,
                               {"matched_via": f"street+zip key {key!r}",
                                "candidate_count": len(ids)})

    # Tier 4: email domain (excludes generic) + address-proximity disambiguation
    domain_hit_ids: list[str] = []
    for d in norm_domains:
        domain_hit_ids.extend(index.get("by_domain", {}).get(d, []))
    domain_hit_ids = sorted(set(domain_hit_ids))
    if domain_hit_ids:
        vid, vrec, why = _closest_vendor(domain_hit_ids, addresses, index)
        if vid and vrec:
            # If there's no address overlap at all and >1 candidate, mark weaker
            ambiguous = len(domain_hit_ids) > 1 and why == "no overlap"
            confidence = 0.78 if ambiguous else (0.92 if len(domain_hit_ids) > 1 else 0.85)
            rule = "EMAIL_DOMAIN_AMBIGUOUS" if ambiguous else \
                   ("EMAIL_DOMAIN_PLUS_LOCATION" if len(domain_hit_ids) > 1 else "EMAIL_DOMAIN")
            return _result(vid, vrec, rule, confidence,
                           {"matched_via": f"domain; tiebreak: {why}",
                            "candidate_count": len(domain_hit_ids)})

    # Tier 5: full address (zip + state + city match) + name fuzz floor
    for inv in (addresses or []):
        i_zip = normalize_zip(inv.get("zip"))
        i_state = (inv.get("state") or "").strip().upper()
        i_city = (inv.get("city") or "").strip().lower()
        if i_zip and i_state and i_city:
            for vid in index.get("by_zip", {}).get(i_zip, []):
                vrec = index["vendors"].get(vid)
                if not vrec:
                    continue
                if vrec.get("state","").upper() != i_state:
                    continue
                if fuzz.partial_ratio(i_city, (vrec.get("city","") or "").lower()) < 80:
                    continue
                if candidate_name and vrec.get("name"):
                    nf = fuzz.token_set_ratio(candidate_name.lower(), vrec["name"].lower()) / 100
                    if nf < 0.40:
                        continue
                return _result(vid, vrec, "ADDR_FULL", 0.90,
                               {"matched_via": f"zip+state+city, name_fuzz>=0.40"})

    # Tier 6: state + strong name fuzz
    if candidate_name and addresses:
        for inv in addresses:
            i_state = (inv.get("state") or "").strip().upper()
            if not i_state:
                continue
            # walk vendors in that state via by_state_city (cheap enough)
            best_vid, best_score = None, 0.0
            for key, vids in index.get("by_state_city", {}).items():
                if not key.startswith(f"{i_state}|"):
                    continue
                for vid in vids:
                    vrec = index["vendors"].get(vid)
                    if not vrec:
                        continue
                    nf = fuzz.token_set_ratio(
                        candidate_name.lower(), (vrec.get("name","") or "").lower()) / 100
                    if nf > best_score:
                        best_score, best_vid = nf, vid
            if best_vid and best_score >= 0.92:
                return _result(best_vid, index["vendors"][best_vid],
                               "STATE_STRONG_NAME", 0.85,
                               {"matched_via": f"state+name fuzz {best_score:.2f}"})

    return None


def _result(vid: str, vrec: dict | None, rule: str, conf: float,
            extra: dict) -> dict:
    return {
        "id": vid,
        "name": (vrec or {}).get("name", ""),
        "matched": True,
        "rule": rule,
        "confidence": conf,
        "vendor_address": {
            "street": (vrec or {}).get("street"),
            "city": (vrec or {}).get("city"),
            "state": (vrec or {}).get("state"),
            "zip": (vrec or {}).get("zip"),
        },
        **extra,
    }
