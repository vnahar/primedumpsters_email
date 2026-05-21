from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from .config import get_settings
from .logging_setup import get_logger

log = get_logger(__name__)

# Field constants per spec §6. Verify these against the actual Zoho schema (§8 item 4).
HAULER_INVOICE_FIELDS = {
    "Task_Type": "service_type",
    "Service_Address_Zip_Code": "service_address_zip",
    "Hauler": "hauler",
    "Vendor_Invoice_Number": "vendor_invoice_number",
    "Line_Item_Type": "line_item_type",
    "Line_Item_Description": "line_item_description",
    "Invoice_Link": "drive_link",
    "Amount_Due": "amount",
    "Bill_Date": "bill_date",
    "Due_Date": "due_date",
    "Mark_Invoice_As": "mark_invoice_as",
    "Hauler_Payment_Link": "hauler_payment_link",
    "Payment_Methods": "payment_methods",
    "Notes": "notes",
    "Status": "status",
}

CREDIT_MEMO_FIELDS = {
    "Task_Type": "service_type",
    "Hauler": "hauler",
    "Credit_Memo_Number": "vendor_invoice_number",
    "Line_Item_Type": "line_item_type",
    "Line_Item_Description": "line_item_description",
    "Credit_Amount": "amount",
    "Issue_Date": "bill_date",
    "Referenced_Invoice_Number": "referenced_invoice_number",
    "Memo_Link": "drive_link",
    "Notes": "notes",
    "Status": "status",
}

SERVICE_TYPE_LABEL = {
    "dumpster": "Dumpster",
    "porta_potty": "Porta Potty",
    "fencing": "Fencing",
    "unknown": "Dumpster",
}

_access_token: str = ""
_access_token_expiry: float = 0.0


def _refresh_access_token() -> str:
    global _access_token, _access_token_expiry
    settings = get_settings()
    if _access_token and time.time() < _access_token_expiry - 60:
        return _access_token
    resp = httpx.post(
        f"{settings.zoho_accounts_url}/oauth/v2/token",
        data={
            "refresh_token": settings.zoho_refresh_token,
            "client_id": settings.zoho_client_id,
            "client_secret": settings.zoho_client_secret,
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
    settings = get_settings()
    url = f"{settings.zoho_api_url}{path}"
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


# --- record CRUD ---


def create_record(module: str, fields: dict[str, Any]) -> str:
    resp = _api("POST", f"/crm/v6/{module}", json={"data": [fields]})
    if resp.status_code >= 400:
        raise RuntimeError(f"zoho create_record {module} failed: {resp.status_code} {resp.text}")
    body = resp.json()
    return body["data"][0]["details"]["id"]


def apply_tags(module: str, record_id: str, tags: list[str]) -> None:
    if not tags:
        return
    tag_param = ",".join(tags)
    resp = _api(
        "POST",
        f"/crm/v6/{module}/{record_id}/actions/add_tags",
        params={"tag_names": tag_param, "over_write": "false"},
    )
    if resp.status_code >= 400:
        log.warning("zoho tag failed", extra={"module": module, "id": record_id, "body": resp.text})


def search_hauler_invoice(
    hauler_id: str, vendor_invoice_number: str, line_item_type: str
) -> str | None:
    settings = get_settings()
    criteria = (
        f"((Hauler:equals:{hauler_id})"
        f"and(Vendor_Invoice_Number:equals:{vendor_invoice_number})"
        f"and(Line_Item_Type:equals:{line_item_type}))"
    )
    resp = _api(
        "GET",
        f"/crm/v6/{settings.zoho_module_hauler_invoice}/search",
        params={"criteria": criteria},
    )
    if resp.status_code == 204:
        return None
    if resp.status_code >= 400:
        log.warning("zoho search failed", extra={"body": resp.text})
        return None
    rows = resp.json().get("data", [])
    return rows[0]["id"] if rows else None


def search_credit_memo(
    hauler_id: str, credit_memo_number: str, line_item_type: str
) -> str | None:
    settings = get_settings()
    criteria = (
        f"((Hauler:equals:{hauler_id})"
        f"and(Credit_Memo_Number:equals:{credit_memo_number})"
        f"and(Line_Item_Type:equals:{line_item_type}))"
    )
    resp = _api(
        "GET",
        f"/crm/v6/{settings.zoho_module_credit_memo}/search",
        params={"criteria": criteria},
    )
    if resp.status_code == 204:
        return None
    if resp.status_code >= 400:
        log.warning("zoho search credit_memo failed", extra={"body": resp.text})
        return None
    rows = resp.json().get("data", [])
    return rows[0]["id"] if rows else None


def find_hauler_invoice_by_number(hauler_id: str, vendor_invoice_number: str) -> str | None:
    """Used by Stage 4 to resolve referenced_invoice_number -> Hauler Invoice id."""
    settings = get_settings()
    criteria = (
        f"((Hauler:equals:{hauler_id})and(Vendor_Invoice_Number:equals:{vendor_invoice_number}))"
    )
    resp = _api(
        "GET",
        f"/crm/v6/{settings.zoho_module_hauler_invoice}/search",
        params={"criteria": criteria},
    )
    if resp.status_code == 204:
        return None
    if resp.status_code >= 400:
        return None
    rows = resp.json().get("data", [])
    return rows[0]["id"] if rows else None


def create_hauler_payment(
    *, hauler_name: str, hauler_invoice_id: str | None, priority: str = "Urgent"
) -> str:
    settings = get_settings()
    body: dict[str, Any] = {
        "Hauler_Name": hauler_name,
        "PO_Number": "PENDING-AUTO",
    }
    if hauler_invoice_id:
        body["Hauler_Invoice"] = hauler_invoice_id
    record_id = create_record(settings.zoho_module_hauler_payments, body)
    if not settings.zoho_blueprint_auto_fires and settings.zoho_add_payment_request_transition_id:
        fire_blueprint(
            module=settings.zoho_module_hauler_payments,
            record_id=record_id,
            transition_id=settings.zoho_add_payment_request_transition_id,
            data={"Priority": priority},
        )
    return record_id


def fire_blueprint(
    *, module: str, record_id: str, transition_id: str, data: dict[str, Any]
) -> None:
    resp = _api(
        "PUT",
        f"/crm/v6/{module}/{record_id}/actions/blueprint",
        json={"blueprint": [{"transition_id": transition_id, "data": data}]},
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"zoho blueprint transition failed: {resp.status_code} {resp.text}"
        )


# --- vendors cache refresh ---


def list_all_vendors() -> list[dict[str, Any]]:
    settings = get_settings()
    out: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = _api(
            "GET",
            f"/crm/v6/{settings.zoho_module_vendors}",
            params={"page": page, "per_page": 200, "fields": "id,Vendor_Name"},
        )
        if resp.status_code == 204:
            break
        if resp.status_code >= 400:
            raise RuntimeError(f"zoho list_vendors failed: {resp.status_code} {resp.text}")
        body = resp.json()
        for row in body.get("data", []):
            out.append({"id": row["id"], "name": row.get("Vendor_Name", "")})
        if not body.get("info", {}).get("more_records"):
            break
        page += 1
    return out


def refresh_vendors_cache() -> Path:
    settings = get_settings()
    settings.vendors_cache_path.parent.mkdir(parents=True, exist_ok=True)
    vendors = list_all_vendors()
    settings.vendors_cache_path.write_text(json.dumps(vendors))
    log.info("vendors cache refreshed", extra={"count": len(vendors)})
    return settings.vendors_cache_path


def load_vendors_cache() -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.vendors_cache_path.exists():
        return []
    return json.loads(settings.vendors_cache_path.read_text())


# --- helpers used by pipeline ---


def hauler_invoice_payload(parse: dict[str, Any], line_item: dict[str, Any], *,
                           hauler_id: str, drive_link: str, status: str,
                           notes: str) -> dict[str, Any]:
    return {
        "Task_Type": SERVICE_TYPE_LABEL.get(parse.get("service_type", "unknown"), "Dumpster"),
        "Service_Address_Zip_Code": (parse.get("service_address_zip") or {}).get("value", ""),
        "Hauler": hauler_id,
        "Vendor_Invoice_Number": (parse.get("vendor_invoice_number") or {}).get("value", ""),
        "Line_Item_Type": line_item.get("description_normalized", "other"),
        "Line_Item_Description": line_item.get("description", ""),
        "Invoice_Link": drive_link,
        "Amount_Due": line_item.get("amount", 0),
        "Bill_Date": (parse.get("bill_date") or {}).get("value"),
        "Due_Date": (parse.get("due_date") or {}).get("value"),
        "Mark_Invoice_As": "Not Paid",
        "Hauler_Payment_Link": parse.get("hauler_payment_link", ""),
        "Payment_Methods": parse.get("payment_methods_listed", ""),
        "Notes": notes,
        "Status": status,
    }


def credit_memo_payload(parse: dict[str, Any], line_item: dict[str, Any], *,
                        hauler_id: str, drive_link: str, status: str,
                        notes: str) -> dict[str, Any]:
    return {
        "Task_Type": SERVICE_TYPE_LABEL.get(parse.get("service_type", "unknown"), "Dumpster"),
        "Hauler": hauler_id,
        "Credit_Memo_Number": (parse.get("vendor_invoice_number") or {}).get("value", ""),
        "Line_Item_Type": line_item.get("description_normalized", "other"),
        "Line_Item_Description": line_item.get("description", ""),
        "Credit_Amount": line_item.get("amount", 0),
        "Issue_Date": (parse.get("bill_date") or {}).get("value"),
        "Referenced_Invoice_Number": parse.get("referenced_invoice_number", ""),
        "Memo_Link": drive_link,
        "Notes": notes,
        "Status": status,
    }
