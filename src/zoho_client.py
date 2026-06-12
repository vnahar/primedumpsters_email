"""Zoho CRM API. Single write target: AP_Emails (one record per email).

Vendor matching is address-first: zip > state > city > name. Name is a soft signal
because the parser occasionally extracts it off-by-a-token.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx
from rapidfuzz import fuzz

from .config import get_settings

log = logging.getLogger(__name__)


# --- picklist mappings (probed live against the org) -----------------------

_TASK_TYPE_BY_SERVICE = {
    "dumpster":    "Dumpster",
    "porta_potty": "Construction Porta Potty",
    "fencing":     "Fencing",
    "unknown":     "Dumpster",
}

# email_type (classifier) -> AP_Emails Email_Type picklist.
# Past Due and Missing Card require those picklist values to exist on the
# AP_Emails Email_Type field in Zoho (Zoho admin task). If they don't exist,
# the API will 400 on the post -- we'll see it immediately in dryrun output.
_EMAIL_TYPE_PICK = {
    "invoice":           "Invoice",
    "credit_memo":       "Credit Memo",
    "hauler_agreement":  "Hauler Agreement",
    "statement":         "Statement",
    "receipt":           "Receipt",
    "paid_confirmation": "Paid Confirmation",
    "past_due":          "Past Due",
    "missing_card":      "Missing Card",
    "other":             "Other",
}

_SENDER_TYPE_PICK = {"automated": "Automated", "real_person": "real_person"}

# Line_Item_Type picklist values (note "Pickup," has a trailing comma in Zoho).
_LINE_ITEM_TYPE_PICK = {
    "rental":             "Rental",
    "overage":            "overage",
    "delivery":           "Delivery",
    "pickup":             "Pickup,",
    "fuel_surcharge":     "Fuel Surcharge",
    "environmental_fee":  "Environmental Fee",
    "administrative_fee": "Administrative Fee",
    "tax":                "Tax",
    "credit":             "Credit",
    "other":              "Other",
}


# --- HTTP auth -------------------------------------------------------------

_access_token: str = ""
_access_token_expiry: float = 0.0


def _refresh_access_token() -> str:
    global _access_token, _access_token_expiry
    s = get_settings()
    if _access_token and time.time() < _access_token_expiry - 60:
        return _access_token
    resp = httpx.post(
        f"{s.zoho_accounts_url}/oauth/v2/token",
        data={
            "refresh_token": s.zoho_refresh_token,
            "client_id": s.zoho_client_id,
            "client_secret": s.zoho_client_secret,
            "grant_type": "refresh_token",
        },
        timeout=30,
    )
    resp.raise_for_status()
    body = resp.json()
    _access_token = body["access_token"]
    _access_token_expiry = time.time() + int(body.get("expires_in", 3600))
    return _access_token


def _headers() -> dict[str, str]:
    return {"Authorization": f"Zoho-oauthtoken {_refresh_access_token()}"}


def _api(method: str, path: str, **kw: Any) -> httpx.Response:
    s = get_settings()
    url = f"{s.zoho_api_url}{path}"
    last: httpx.Response = httpx.Response(status_code=500)
    for attempt in range(3):
        resp = httpx.request(method, url, headers=_headers(), timeout=60, **kw)
        last = resp
        if resp.status_code == 401:
            global _access_token_expiry
            _access_token_expiry = 0
            continue
        if resp.status_code in (429, 500, 502, 503):
            time.sleep(2 ** attempt)
            continue
        return resp
    return last


# --- generic record CRUD ---------------------------------------------------


def create_record(module: str, fields: dict[str, Any]) -> str:
    resp = _api("POST", f"/crm/v6/{module}", json={"data": [fields]})
    if resp.status_code >= 400:
        raise RuntimeError(f"zoho create {module} failed: {resp.status_code} {resp.text}")
    return resp.json()["data"][0]["details"]["id"]


# Hauler_Payments picklist values (probed earlier against live Zoho):
#   Priority = Urgent/threatening | Past Due | New Order
#   Source   = Urgent Payment Email | Staff Created | Live Order |
#              Payment Clerk Created | CS Created
#   Payment_Status = Payment Request | Under Review | ...
def create_hauler_payment(
    *,
    hauler_vendor_id: str,
    invoice_number: str | None,
    ap_email_record_name: str | None,
    amount: float | None,
    priority: str = "Urgent/threatening",
    source: str = "Urgent Payment Email",
    email_content: str = "",
) -> str | None:
    """Create a Hauler_Payments record per spec §4 Stage 4.

    Called when:
      - email_type == 'invoice' AND is_urgent
      - email_type == 'missing_card' (always)
      - email_type == 'past_due' AND (is_urgent OR sender_type == 'real_person')

    Returns the new Hauler_Payments record id, or None if vendor wasn't matched
    (we don't create orphan payment requests).
    """
    if not hauler_vendor_id:
        log.info("skip Hauler_Payments: no matched vendor")
        return None
    body: dict[str, Any] = {
        "Hauler_Name": hauler_vendor_id,
        "PO_Number": "PENDING-AUTO",
        "Priority": priority,
        "Source": source,
        "Payment_Status": "Payment Request",
    }
    # Hauler_Invoice on Hauler_Payments is a free-text field. Carry the vendor
    # invoice # AND the AP_Emails record number so the Payments Team can trace
    # back to either source.
    inv_ref_parts = []
    if invoice_number:
        inv_ref_parts.append(invoice_number)
    if ap_email_record_name:
        inv_ref_parts.append(f"(AP: {ap_email_record_name})")
    if inv_ref_parts:
        body["Hauler_Invoice"] = " ".join(inv_ref_parts)[:255]
    if amount is not None:
        body["Amount"] = amount
    if email_content:
        body["Email_Content"] = email_content[:32000]
    return create_record("Hauler_Payments", body)


def hauler_payments_priority(email_type: str, is_urgent: bool) -> str:
    """Map our pipeline classification -> Zoho Hauler_Payments Priority picklist."""
    if is_urgent or email_type == "missing_card":
        return "Urgent/threatening"
    if email_type == "past_due":
        return "Past Due"
    return "New Order"


def hauler_payments_source(is_urgent: bool) -> str:
    return "Urgent Payment Email" if is_urgent else "Payment Clerk Created"


def attach_file(module: str, record_id: str, filename: str, mime_type: str, data: bytes) -> str | None:
    """Attach a file (e.g. invoice PDF) to a Zoho record. Returns attachment id on success."""
    s = get_settings()
    url = f"{s.zoho_api_url}/crm/v6/{module}/{record_id}/Attachments"
    files = {"file": (filename, data, mime_type or "application/octet-stream")}
    resp = None
    for attempt in range(3):
        resp = httpx.post(url, headers=_headers(), files=files, timeout=120)
        if resp.status_code == 401:
            global _access_token_expiry
            _access_token_expiry = 0
            continue
        if resp.status_code in (429, 500, 502, 503):
            time.sleep(2 ** attempt)
            continue
        break
    if not resp or resp.status_code >= 400:
        log.warning("zoho attach failed module=%s id=%s file=%s status=%s body=%s",
                    module, record_id, filename,
                    resp.status_code if resp else "?",
                    resp.text[:300] if resp else "no response")
        return None
    body = resp.json()
    return body["data"][0]["details"].get("id") if body.get("data") else None


def search_ap_email_by_invoice_number(invoice_number: str) -> str | None:
    """Dedup: returns the existing AP_Email id with this invoice number, if any."""
    if not invoice_number:
        return None
    s = get_settings()
    criteria = f"(Hauler_Invoice_Number:equals:{invoice_number})"
    resp = _api("GET", f"/crm/v6/{s.zoho_module_ap_emails}/search",
                params={"criteria": criteria, "fields": "id,Hauler_Invoice_Number"})
    if resp.status_code == 204 or resp.status_code >= 400:
        return None
    rows = resp.json().get("data", [])
    return rows[0]["id"] if rows else None


# --- vendor matching (address-first) ---------------------------------------

_SAAS_NOTIFIER_DOMAINS = {
    "intuit.com", "notification.intuit.com", "quickbooks.intuit.com",
    "servicecore.com", "authorize.net", "yourdocket.com", "docket.com",
    "stripe.com", "paypal.com", "venmo.com", "applepay.com",
    "gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com",
}


def _sender_domain(from_addr: str) -> str:
    m = re.search(r"<([^>]+)>", from_addr or "")
    addr = (m.group(1) if m else (from_addr or "")).strip().lower()
    if "@" not in addr:
        return ""
    return addr.split("@", 1)[1]


_INTERNAL_DOMAINS = {"primedumpster.com"}


def _is_real_vendor_domain(from_addr: str) -> bool:
    d = _sender_domain(from_addr)
    if not d:
        return False
    return d not in _SAAS_NOTIFIER_DOMAINS and d not in _INTERNAL_DOMAINS


def _zip5(z: str | None) -> str:
    return (z or "").strip()[:5]


def _vendor_emails(row: dict[str, Any]) -> list[str]:
    out = []
    for k in ("Email", "Email_2", "Email_3", "Email_4"):
        v = (row.get(k) or "").strip().lower()
        if v:
            out.append(v)
    return out


# Vendor fields we pull from Zoho on every search.
_VENDOR_FIELDS = (
    "id,Vendor_Name,City,State,Zip_Code,Street,"
    "Email,Email_2,Email_3,Email_4,"
    "Phone,Phone_2,Phone_3,"
    "Website,Vendor_Active_Unchecked_is_innactive"
)

# Many vendor records carry the address in the Vendor_Name parenthetical
# (e.g. "BWI Sanitation (Brookline, MO 65619)") rather than in the structured
# City/State/Zip_Code fields. We parse it as a fallback.
_PAREN_ADDR_RE = re.compile(r"\(([A-Za-z .'\-]+?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)\)")


def _vendor_address(row: dict[str, Any]) -> dict[str, str]:
    city = (row.get("City") or "").strip()
    state = (row.get("State") or "").strip().upper()
    zip_code = _zip5(row.get("Zip_Code"))
    if not (city and state and zip_code):
        m = _PAREN_ADDR_RE.search(row.get("Vendor_Name") or "")
        if m:
            if not city:     city = m.group(1).strip()
            if not state:    state = m.group(2).upper()
            if not zip_code: zip_code = m.group(3)[:5]
    return {"city": city, "state": state, "zip": zip_code}


def _vendor_base_name(name: str) -> str:
    return _PAREN_ADDR_RE.sub("", name or "").strip()


def _digits(s: str) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def _vendor_phones(row: dict[str, Any]) -> list[str]:
    return [_digits(row.get(k, "")) for k in ("Phone", "Phone_2", "Phone_3") if row.get(k)]


def _normalize_domain(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    return s.split("/")[0].strip()


def _search_vendors(criteria: str, per_page: int = 50) -> list[dict[str, Any]]:
    s = get_settings()
    resp = _api(
        "GET", f"/crm/v6/{s.zoho_module_vendors}/search",
        params={"criteria": criteria, "per_page": per_page, "fields": _VENDOR_FIELDS},
    )
    if resp.status_code == 204 or resp.status_code >= 400:
        return []
    return resp.json().get("data", []) or []


def _candidates_by_email(sender_email: str) -> list[dict[str, Any]]:
    e = sender_email.strip().lower()
    if not e:
        return []
    parts = []
    for field in ("Email", "Email_2", "Email_3", "Email_4"):
        parts.append(f"({field}:equals:{e})")
    return _search_vendors("(" + "or".join(parts) + ")", per_page=10)


def _candidates_by_email_domain(sender_email: str) -> list[dict[str, Any]]:
    """Find vendors whose email field contains the same @domain.tld as the sender.
    Skipped for generic mailbox providers (gmail/yahoo/etc)."""
    e = (sender_email or "").strip().lower()
    if "@" not in e:
        return []
    domain = "@" + e.split("@", 1)[1]
    GENERIC = {"@gmail.com","@yahoo.com","@outlook.com","@hotmail.com","@aol.com",
               "@icloud.com","@msn.com","@comcast.net","@verizon.net","@sbcglobal.net"}
    if domain in GENERIC:
        return []
    parts = []
    for field in ("Email", "Email_2", "Email_3", "Email_4"):
        parts.append(f"({field}:contains:{domain})")
    return _search_vendors("(" + "or".join(parts) + ")", per_page=25)


def _candidates_by_zip(zip5: str) -> list[dict[str, Any]]:
    if not zip5:
        return []
    return _search_vendors(f"(Zip_Code:equals:{zip5})", per_page=50)


def _candidates_by_state_and_name(state: str, name_token: str) -> list[dict[str, Any]]:
    if not state or not name_token:
        return []
    return _search_vendors(
        f"((State:equals:{state})and(Vendor_Name:starts_with:{name_token}))", per_page=50,
    )


def _candidates_by_state(state: str) -> list[dict[str, Any]]:
    if not state:
        return []
    return _search_vendors(f"(State:equals:{state})", per_page=100)


def _candidates_by_name(name_token: str) -> list[dict[str, Any]]:
    if not name_token:
        return []
    return _search_vendors(f"(Vendor_Name:starts_with:{name_token})", per_page=50)


def _name_search_token(candidate_name: str) -> str:
    s = (candidate_name or "").lower()
    s = re.sub(r"[.,&'\"\-]", "", s)
    s = re.sub(r"\b(inc|llc|corp|ltd|co|company|services?)\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    STOP = {"of", "and", "the", "a", "an"}
    for t in s.split():
        if len(t) >= 2 and t not in STOP:
            return t
    return s.split()[0] if s.split() else s


def _signals(row: dict[str, Any], *,
             candidate_name: str, hauler: dict[str, Any], sender_email: str) -> dict[str, Any]:
    """Compute all individual match signals between this vendor row and the invoice."""
    v_addr = _vendor_address(row)
    v_emails = _vendor_emails(row)
    v_phones = _vendor_phones(row)
    v_domain = _normalize_domain(row.get("Website", ""))
    v_base_name = _vendor_base_name(row.get("Vendor_Name", ""))

    inv_addr = hauler.get("address") or {}
    inv_zip = _zip5(inv_addr.get("zip"))
    inv_state = (inv_addr.get("state") or "").strip().upper()
    inv_city = (inv_addr.get("city") or "").strip().lower()
    inv_phone = _digits(hauler.get("phone", ""))
    inv_email = (hauler.get("email") or "").strip().lower()
    inv_website = _normalize_domain(hauler.get("website", ""))

    sender_email_clean = (sender_email or "").strip().lower()

    email_sender = bool(sender_email_clean and sender_email_clean in v_emails)
    email_invoice = bool(inv_email and inv_email in v_emails)
    phone_match = bool(inv_phone and inv_phone in v_phones)
    website_match = bool(inv_website and v_domain and inv_website == v_domain)

    # Domain match: sender email AND vendor email share the same domain
    # (e.g. ar@capitalwaste.net vs glewis@capitalwaste.net). Strong signal because
    # business email domains are typically unique to a single vendor.
    def _dom(addr: str) -> str:
        return addr.split("@", 1)[1] if "@" in addr else ""
    sender_dom = _dom(sender_email_clean)
    inv_dom = _dom(inv_email)
    v_doms = {_dom(e) for e in v_emails}
    v_doms.discard("")
    # Skip generic mailbox providers -- domain alone isn't unique to a vendor there
    GENERIC = {"gmail.com","yahoo.com","outlook.com","hotmail.com","aol.com",
               "icloud.com","msn.com","comcast.net","verizon.net","sbcglobal.net"}
    email_domain_match = False
    if sender_dom and sender_dom not in GENERIC and sender_dom in v_doms:
        email_domain_match = True
    if inv_dom and inv_dom not in GENERIC and inv_dom in v_doms:
        email_domain_match = True

    zip_match = bool(inv_zip and v_addr["zip"] and inv_zip == v_addr["zip"])
    state_match = bool(inv_state and v_addr["state"] and inv_state == v_addr["state"])
    state_conflict = bool(inv_state and v_addr["state"] and inv_state != v_addr["state"])
    city_match = False
    city_score = 0.0
    if inv_city and v_addr["city"]:
        city_score = fuzz.partial_ratio(inv_city, v_addr["city"].lower()) / 100.0
        city_match = city_score >= 0.80

    name_score = (fuzz.token_set_ratio(candidate_name.lower(), v_base_name.lower()) / 100.0
                  if candidate_name and v_base_name else 0.0)

    return {
        "email_sender": email_sender,
        "email_invoice": email_invoice,
        "email_domain": email_domain_match,
        "phone": phone_match,
        "website": website_match,
        "zip": zip_match,
        "state": state_match,
        "state_conflict": state_conflict,
        "city_match": city_match,
        "city_score": round(city_score, 2),
        "name": round(name_score, 2),
        "vendor_address": v_addr,
    }


def _apply_rules(sig: dict[str, Any]) -> tuple[str | None, float]:
    """Tiered rule check. Returns (rule_id, confidence) or (None, 0.0)."""
    if sig["state_conflict"] and not (sig["email_sender"] or sig["email_invoice"]
                                       or sig["email_domain"] or sig["phone"] or sig["website"]):
        return None, 0.0
    if sig["email_sender"]:    return "EMAIL_SENDER_EXACT", 1.00
    if sig["email_invoice"]:   return "EMAIL_HAULER_PRINTED", 0.98
    if sig["phone"]:           return "PHONE_EXACT", 0.95
    if sig["website"]:         return "WEBSITE_EXACT", 0.95
    # Email domain match (e.g. sender ar@capitalwaste.net, vendor email
    # glewis@capitalwaste.net). Combine with state confirmation when possible
    # to disambiguate multi-location vendors that share a domain.
    if sig["email_domain"] and (sig["state"] or sig["zip"]):
        return "EMAIL_DOMAIN_PLUS_LOCATION", 0.92
    if sig["email_domain"]:
        return "EMAIL_DOMAIN", 0.80
    if sig["zip"] and sig["state"] and sig["city_match"] and sig["name"] >= 0.40:
        return "ADDR_FULL", 0.95
    if sig["city_match"] and sig["state"] and sig["name"] >= 0.80:
        return "CITY_STATE_NAME", 0.90
    if sig["state"] and sig["zip"] and sig["name"] >= 0.60:
        return "STATE_ZIP_NAME", 0.85
    if sig["state"] and sig["name"] >= 0.92:
        return "STATE_STRONG_NAME", 0.85
    return None, 0.0


def find_vendor(
    candidate_name: str,
    hauler: dict[str, Any] | None = None,
    sender_email: str = "",
) -> dict[str, Any]:
    """Tiered rule-based vendor matcher.

    Tries the local pre-built index first (handles multi-location vendors via
    address-proximity tiebreaker). Falls back to live Zoho Vendors search if
    the index is missing/stale or returns no match.

    Returns {
      id, name, matched, rule, confidence, signals, best_guess, diagnostics, ...
    }
    """
    s = get_settings()
    h = hauler or {}
    addr = h.get("address") or {}
    # Multi-value fields from the new parser schema (with singular fallback)
    inv_emails: list[str] = list(h.get("emails") or [])
    if h.get("email") and h["email"] not in inv_emails:
        inv_emails.append(h["email"])
    # Don't use Prime Dumpster's own internal addresses (forwarders like
    # nichole@/dispatch@/ap@primedumpster.com) as vendor-matching signals --
    # they belong to the customer, not the hauler, and have polluted some
    # vendor records' Email fields.
    INTERNAL_DOMS = {"primedumpster.com"}
    se_dom = sender_email.split("@", 1)[1].lower() if "@" in sender_email else ""
    if sender_email and se_dom not in INTERNAL_DOMS and sender_email not in inv_emails:
        inv_emails.append(sender_email)
    inv_emails = [e for e in inv_emails
                  if "@" in e and e.split("@", 1)[1].lower() not in INTERNAL_DOMS]
    inv_phones: list[str] = list(h.get("phones") or [])
    if h.get("phone") and h["phone"] not in inv_phones:
        inv_phones.append(h["phone"])
    inv_addresses: list[dict] = list(h.get("addresses") or [])
    if addr and addr not in inv_addresses:
        inv_addresses.append(addr)
    inv_website = h.get("website", "")

    # --- INDEX-FIRST PATH ---
    try:
        from . import vendor_index
        idx = vendor_index.load_index()
        if idx is not None:
            hit = vendor_index.match_via_index(
                candidate_name=candidate_name,
                emails=inv_emails,
                phones=inv_phones,
                addresses=inv_addresses,
                website=inv_website,
                index=idx,
            )
            if hit:
                hit["source"] = "index"
                return hit
    except Exception as exc:
        log.warning("vendor_index lookup failed; falling back to live search: %s", exc)

    # --- LIVE SEARCH FALLBACK (legacy path, for when index is missing/stale) ---
    name_token = _name_search_token(candidate_name)
    inv_zip = _zip5(addr.get("zip"))
    inv_state = (addr.get("state") or "").strip().upper()

    # collect candidates from multiple search angles
    pool: dict[str, dict[str, Any]] = {}
    def add_rows(rows: list[dict[str, Any]]) -> None:
        for r in rows:
            rid = r.get("id")
            if rid and rid not in pool:
                pool[rid] = r

    if _is_real_vendor_domain(sender_email):
        add_rows(_candidates_by_email(sender_email))
        add_rows(_candidates_by_email_domain(sender_email))
    if h.get("email"):
        add_rows(_candidates_by_email(h["email"]))
        add_rows(_candidates_by_email_domain(h["email"]))
    if inv_zip:
        add_rows(_candidates_by_zip(inv_zip))
    if inv_state and name_token:
        add_rows(_candidates_by_state_and_name(inv_state, name_token))
    if not pool and inv_state:
        add_rows(_candidates_by_state(inv_state))
    if not pool and name_token:
        add_rows(_candidates_by_name(name_token))

    if not pool:
        return {
            "id": s.unknown_hauler_id or "", "name": "Unknown Hauler",
            "matched": False, "rule": None, "confidence": 0.0,
            "best_guess": None, "diagnostics": "no vendor candidates returned from Vendors search",
        }

    # Try each candidate against the rule ladder; keep the best
    confirmed: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
    near_misses: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
    for row in pool.values():
        sig = _signals(row, candidate_name=candidate_name, hauler=h, sender_email=sender_email)
        rule, conf = _apply_rules(sig)
        if rule:
            confirmed.append((conf, rule, row, sig))
        else:
            # rough "closeness" score for picking best guess on failure
            closeness = (
                0.40 * (1.0 if sig["email_sender"] or sig["email_invoice"] else 0.0)
                + 0.30 * (1.0 if sig["zip"] else 0.0)
                + 0.10 * (1.0 if sig["state"] else 0.0)
                + 0.05 * sig["city_score"]
                + 0.15 * sig["name"]
            )
            near_misses.append((closeness, row, sig))

    if confirmed:
        confirmed.sort(key=lambda x: x[0], reverse=True)
        conf, rule, row, sig = confirmed[0]
        return {
            "id": row["id"],
            "name": row.get("Vendor_Name", ""),
            "matched": True,
            "rule": rule,
            "confidence": conf,
            "signals": {k: v for k, v in sig.items() if k not in ("vendor_address",)},
            "vendor_address": sig["vendor_address"],
        }

    near_misses.sort(key=lambda x: x[0], reverse=True)
    best_closeness, best_row, best_sig = near_misses[0]
    diag = _format_diagnostics(best_sig, best_row, h, candidate_name, sender_email, best_closeness)
    return {
        "id": s.unknown_hauler_id or "",
        "name": "Unknown Hauler",
        "matched": False,
        "rule": None,
        "confidence": 0.0,
        "closeness": round(best_closeness, 3),
        "best_guess": best_row.get("Vendor_Name"),
        "best_guess_id": best_row.get("id"),
        "best_guess_state": best_row.get("State"),
        "signals": {k: v for k, v in best_sig.items() if k not in ("vendor_address",)},
        "vendor_address": best_sig["vendor_address"],
        "diagnostics": diag,
    }


def _format_diagnostics(sig: dict[str, Any], row: dict[str, Any], hauler: dict[str, Any],
                        candidate_name: str, sender_email: str, closeness: float) -> str:
    """Human-readable explanation of why no rule fired. Appended to AP_Emails.Summary."""
    addr = hauler.get("address") or {}
    parts = [
        f"Hauler match: NOT FOUND",
        f"Parsed: {candidate_name!r}  ({addr.get('city','')}, {addr.get('state','')} {addr.get('zip','')})",
        f"Sender: {sender_email or '(none)'}",
    ]
    if hauler.get("email") or hauler.get("phone") or hauler.get("website"):
        parts.append(f"Invoice contact: email={hauler.get('email','')!r} phone={hauler.get('phone','')!r} web={hauler.get('website','')!r}")
    parts.append(f"Best candidate: {row.get('Vendor_Name','')!r}")
    parts.append(
        f"Signals: email_sender={sig['email_sender']} email_invoice={sig['email_invoice']} "
        f"phone={sig['phone']} website={sig['website']} "
        f"zip={sig['zip']} state={sig['state']} city={sig['city_score']} name={sig['name']}"
    )
    parts.append(f"Closeness score: {closeness:.2f}")
    parts.append("Action: AP team to verify identity / create vendor record if new.")
    return "\n".join(parts)


# --- AP_Emails payload -----------------------------------------------------


def _iso_date(mmddyyyy: str | None) -> str | None:
    # Zoho v6 expects ISO YYYY-MM-DD; parser emits MM/DD/YYYY.
    if not mmddyyyy:
        return None
    parts = mmddyyyy.split("/")
    if len(parts) != 3:
        return None
    m, d, y = parts
    try:
        return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
    except ValueError:
        return None


def _is_urgent_to_pick(b: Any) -> str:
    return "Yes" if bool(b) else "No"


def _line_items_summary(parse: dict[str, Any]) -> tuple[str, str, str]:
    """Return (line_items_one_liner, descriptions_blob, primary_line_item_type)."""
    items = parse.get("line_items") or []
    if not items:
        return "", "", "Other"
    summary = ", ".join(
        f"{li.get('description_normalized','other')} ${li.get('amount',0)}"
        for li in items
    )[:255]
    descriptions = "\n".join(
        f"[{i+1}] {li.get('description_normalized','other')}: "
        f"${li.get('amount',0)} -- {li.get('description','')}"
        for i, li in enumerate(items)
    )[:32000]
    # pick the first item's normalized type as the picklist value
    first_norm = items[0].get("description_normalized", "other")
    primary = _LINE_ITEM_TYPE_PICK.get(first_norm, "Other")
    return summary, descriptions, primary


def ap_email_payload(
    *,
    parse: dict[str, Any] | None,
    classification: dict[str, Any],
    vendor: dict[str, Any],
    sender_email: str,
    drive_link: str,
    status: str,
    extra_summary_tag: str = "",
    match_diagnostics: str = "",
    record_tag: str = "",
    hauler_printed_email: str = "",
    decisions: list[str] | None = None,
) -> dict[str, Any]:
    """Build a single AP_Emails record. Only fields we actually have data for are
    included -- no defaulting Task_Type / Mark_Invoice_As / Line_Item_Type when
    there is no parse. AP team sees an empty field instead of a misleading default.

    Side effect: appends one-line "WHY" entries to the optional `decisions` list
    so callers can persist an audit trail (per-email JSON + Summary section).
    """
    cls = classification or {}
    par = parse or {}
    log_decisions = decisions if decisions is not None else []

    def _decide(field: str, value: Any, reason: str) -> None:
        log_decisions.append(f"{field} = {value!r}  <-  {reason}")

    base_summary = (cls.get("summary") or "")[:16000]
    if extra_summary_tag:
        base_summary = f"[{extra_summary_tag}] " + base_summary
    # Hauler-printed email/phone/website surfaced into the summary until/unless
    # dedicated AP_Emails fields are added by the Zoho admin.
    hauler_contact_lines = []
    if hauler_printed_email:
        hauler_contact_lines.append(f"Hauler printed email: {hauler_printed_email}")
    hauler_phone = ((par.get("hauler") or {}).get("phone") or "").strip()
    hauler_website = ((par.get("hauler") or {}).get("website") or "").strip()
    if hauler_phone:
        hauler_contact_lines.append(f"Hauler printed phone: {hauler_phone}")
    if hauler_website:
        hauler_contact_lines.append(f"Hauler printed website: {hauler_website}")
    if hauler_contact_lines:
        base_summary = base_summary + "\n\n--- Hauler Contact (from invoice) ---\n" + "\n".join(hauler_contact_lines)

    # Capture the rest of the model's signals (payment link, notes, low-conf
    # fields) so the AP team has the full picture without opening Raw_JSON_Data.
    extras = []
    pay_link = (par.get("hauler_payment_link") or "").strip()
    if pay_link:
        extras.append(f"Hauler payment link: {pay_link}")
    model_notes = (par.get("notes") or "").strip()
    if model_notes:
        extras.append(f"Notes: {model_notes}")
    uncertain = par.get("uncertain_fields") or []
    if uncertain:
        extras.append(f"Low-confidence fields: {', '.join(uncertain[:12])}")
    if extras:
        base_summary = base_summary + "\n\n--- Extraction Detail ---\n" + "\n".join(extras)

    if match_diagnostics:
        base_summary = base_summary + "\n\n--- Hauler Match Diagnostics ---\n" + match_diagnostics
    # The decisions log is appended LAST so it always reflects the final
    # field assignments (it's populated by _decide() calls below).
    summary_placeholder = "\n\n--- Pipeline Decisions ---\n{DECISIONS}"
    base_summary = base_summary + summary_placeholder
    summary = base_summary[:32000]

    # Single source of truth: the merged analyze_email() call returns
    # email_type directly. No classifier/parser override needed -- the model
    # saw everything (text + PDFs + images) before deciding.
    effective_email_type = cls.get("email_type", "other")
    et_conf = cls.get("email_type_confidence")
    _decide("Email_Type", _EMAIL_TYPE_PICK.get(effective_email_type, "Other"),
            f"model email_type={effective_email_type!r} (conf {et_conf})")

    # Defensive Email validation: Zoho rejects creates with malformed or
    # >100-char Email values (Square/Xero/SwipeSimple sometimes drop base64
    # reply tokens or empty <> brackets in headers that bypass earlier
    # filters). Omit the field entirely rather than crashing the create.
    safe_email = sender_email if (
        sender_email and "@" in sender_email and len(sender_email) <= 100
    ) else ""

    # Always-present fields (from classifier + sender + status)
    body: dict[str, Any] = {
        "Email_Type":   _EMAIL_TYPE_PICK.get(effective_email_type, "Other"),
        "Sender_Type":  _SENDER_TYPE_PICK.get(cls.get("sender_type", "automated"), "Automated"),
        "Is_Urgent":    _is_urgent_to_pick(cls.get("is_urgent")),
        "Summary":      summary,
        "Status":       status,
    }
    if safe_email:
        body["Email"] = safe_email
    if record_tag:
        body["Tag"] = record_tag
    if vendor and vendor.get("id"):
        body["Hauler_Name"] = vendor["id"]
        _decide("Hauler_Name", vendor.get("name", vendor["id"]),
                f"matcher rule={vendor.get('rule')} conf={vendor.get('confidence')} "
                f"via={vendor.get('matched_via', '?')}")
    else:
        _decide("Hauler_Name", "<unmatched>",
                f"matcher did not return an id; diagnostics: {vendor.get('diagnostics','-') if vendor else 'no vendor obj'}")
    _decide("Email", safe_email or "<omitted>",
            f"input={sender_email!r}; omitted if missing @ or >100 chars "
            "(precedence: model hauler.email -> Reply-To -> sender_email)")

    # Either the classifier referenced an invoice number OR the parser extracted one.
    invoice_number = (par.get("vendor_invoice_number") or {}).get("value") \
        or cls.get("referenced_invoice_number") or ""
    if invoice_number:
        body["Hauler_Invoice_Number"] = invoice_number

    # Drive link only if it actually looks like a URL (Zoho website field is strict).
    if drive_link and re.match(r"^https?://", drive_link):
        body["Invoice_Link"] = drive_link

    # Fields below are populated ONLY if the parser extracted them. No defaults.
    if par:
        import json
        hauler = par.get("hauler") or {}
        hauler_addr = hauler.get("address") or {}
        total = (par.get("total_amount") or {}).get("value")
        bill_date = _iso_date((par.get("bill_date") or {}).get("value"))
        due_date = _iso_date((par.get("due_date") or {}).get("value"))
        service_zip = (par.get("service_address_zip") or {}).get("value", "") or ""
        payment_methods = (par.get("payment_methods_listed") or "")[:255]
        overall_conf = par.get("overall_confidence")
        service_type = par.get("service_type")
        doc_type = par.get("document_type", "")

        # Amount_Due: trust the model's decision (it saw full context and
        # decided what's actually owed -- 0 for receipts/paid, the balance for
        # statements, negative for credits, etc.). Fall back to total_amount
        # only if the model didn't supply amount_due.
        model_amount_due = par.get("amount_due")
        if model_amount_due is not None:
            body["Amount_Due"] = model_amount_due
            _decide("Amount_Due", model_amount_due,
                    f"model.amount_due (total_amount.value={total})")
        elif total is not None and effective_email_type not in ("receipt", "paid_confirmation", "credit_memo"):
            body["Amount_Due"] = total
            _decide("Amount_Due", total,
                    f"fell back to total_amount.value because model.amount_due was null "
                    f"and email_type={effective_email_type!r}")
        else:
            _decide("Amount_Due", "<unset>",
                    f"no value: model.amount_due={model_amount_due!r}, "
                    f"total={total!r}, email_type={effective_email_type!r}")
        if bill_date:
            body["Bill_Date"] = bill_date
        if due_date:
            body["Due_Date"] = due_date
        if service_zip:
            body["Service_Address_Zip_Code"] = service_zip
        if payment_methods:
            body["Payment_Methods"] = payment_methods
        if overall_conf is not None:
            body["Overall_Confidence"] = str(overall_conf)[:255]
        if service_type and service_type != "unknown":
            body["Task_Type"] = [_TASK_TYPE_BY_SERVICE[service_type]]

        # Hauler contact info (newly-added AP_Emails fields).
        if hauler.get("phone"):
            body["Phone_Number"] = hauler["phone"][:30]
        if hauler.get("website"):
            body["Website"] = hauler["website"][:255]
        if hauler_addr.get("state"):
            body["State"] = hauler_addr["state"][:255]
        # Build Address field from the primary address PLUS any extras the
        # model found in hauler.addresses[]. Multi-location haulers often
        # print header (HQ) + footer (remit-to / branch) addresses on the
        # same invoice -- preserve both so AP can verify.
        addr_lines = []
        def _fmt_addr(a: dict) -> str:
            return ", ".join(p for p in (
                a.get("street"), a.get("city"), a.get("state"), a.get("zip"),
            ) if p)
        primary_str = _fmt_addr(hauler_addr)
        if primary_str:
            addr_lines.append(primary_str)
        for extra in (hauler.get("addresses") or []):
            s = _fmt_addr(extra)
            if s and s != primary_str:
                label = (extra.get("label") or "other").strip()
                addr_lines.append(f"({label}) {s}")
        if addr_lines:
            body["Address"] = "\n".join(addr_lines)[:2000]

        # Raw JSON for audit / debugging (truncated to field's 2000 char limit).
        body["Raw_JSON_Data"] = json.dumps(par, default=str, separators=(",", ":"))[:2000]

        # Mark_Invoice_As: trust the model's decision. "Paid" or "Unpaid" are
        # set directly; "" means CLEAR the field (PUT must send null, otherwise
        # the prior value sticks); missing key falls back to type-based heuristic.
        model_mark = par.get("mark_invoice_as")
        if isinstance(model_mark, str) and model_mark.strip() in ("Paid", "Unpaid"):
            body["Mark_Invoice_As"] = model_mark.strip()
            _decide("Mark_Invoice_As", model_mark.strip(), "model.mark_invoice_as")
        elif isinstance(model_mark, str) and model_mark.strip() == "":
            # Don't write the key at all -- Zoho rejects null on CREATE for
            # picklist fields. Explicit clear-on-update is handled by callers
            # who PUT with a clear flag.
            _decide("Mark_Invoice_As", "<omitted>",
                    "model returned empty string -> omit key (CREATE-safe)")
        elif effective_email_type in ("receipt", "paid_confirmation"):
            body["Mark_Invoice_As"] = "Paid"
            _decide("Mark_Invoice_As", "Paid",
                    f"fallback: model gave no value, email_type={effective_email_type}")
        elif effective_email_type == "credit_memo":
            _decide("Mark_Invoice_As", "<unset>", "credit_memo -> neither Paid nor Unpaid")
        elif par.get("line_items"):
            body["Mark_Invoice_As"] = "Unpaid"
            _decide("Mark_Invoice_As", "Unpaid",
                    f"fallback: line items present and email_type={effective_email_type}")

        if par.get("line_items"):
            li_summary, li_descriptions, primary_li_type = _line_items_summary(par)
            if li_summary:
                body["Line_Items"] = li_summary
            if li_descriptions:
                body["Line_Item_Description"] = li_descriptions
            body["Line_Item_Type"] = primary_li_type

        # Statement-specific fields. Amount_Due was already set above from
        # the model's amount_due decision; we just need the statement number here.
        stmt = par.get("statement_fields") or {}
        if stmt.get("statement_number"):
            body["Statement_Number"] = stmt["statement_number"][:255]

        # Receipt-specific fields.
        rec = par.get("receipt_fields") or {}
        if rec.get("receipt_number"):
            body["Receipt_Number_if_any"] = str(rec["receipt_number"])[:255]
        if rec.get("transaction_reference_number"):
            body["Transaction_Reference_Number"] = str(rec["transaction_reference_number"])[:255]
        if rec.get("check_or_ach_number"):
            body["Check_ACH_Number_or_Other"] = str(rec["check_or_ach_number"])[:255]
        cc_type = (rec.get("credit_card_type") or "").strip()
        if cc_type in ("Visa", "MasterCard", "Amex", "Discovery"):
            body["Credit_Card_Type"] = cc_type
        if rec.get("last_four_credit_card"):
            body["Last_Four_Credit_Card"] = str(rec["last_four_credit_card"])[:4]
        # Note: receipt amount_paid is NOT mapped to Amount_Due (that field
        # tracks outstanding balance, not historical payments). The receipt
        # amount lives in Line_Items/Summary instead.

    # Render decisions log into Summary now that every _decide() has fired.
    decisions_text = "\n".join(log_decisions) if log_decisions else "(none recorded)"
    body["Summary"] = body["Summary"].replace("{DECISIONS}", decisions_text)[:32000]
    return body
