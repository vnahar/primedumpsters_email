"""Gmail label taxonomy per spec §7."""
from __future__ import annotations

from . import gmail_client
from .logging_setup import get_logger

log = get_logger(__name__)

# Status labels -- every email gets exactly one
INCOMING = "ap-incoming"
PROCESSED_DUMPSTER = "ap-processed-dumpster-invoice"
PROCESSED_PORTA_POTTY = "ap-processed-porta-potty-invoice"
PROCESSED_FENCING = "ap-processed-fencing-invoice"
CREDIT_MEMO_PROCESSED = "ap-credit-memo-processed"
STATEMENTS = "ap-statements"
RECEIPTS = "ap-receipts"
PAST_DUE = "ap-past-due"
MISSING_CARD = "ap-missing-card"
ARCHIVED_PAID = "ap-archived-paid"
HAULER_AGREEMENT_FORWARDED = "ap-hauler-agreement-forwarded"
OTHER = "ap-other"
NO_INVOICE = "ap-no-invoice"
DUPLICATE = "ap-duplicate"

# Modifier labels -- applied alongside a status label
OVERAGE = "ap-overage"
PAST_DUE_NOTIFIED = "ap-past-due-notified"
MISSING_CARD_NOTIFIED = "ap-missing-card-notified"
NEEDS_REVIEW = "ap-needs-review"
UNKNOWN_HAULER = "ap-unknown-hauler"
UNSUPPORTED_FORMAT = "ap-unsupported-format"
ERROR = "ap-error"

ALL = [
    INCOMING, PROCESSED_DUMPSTER, PROCESSED_PORTA_POTTY, PROCESSED_FENCING,
    CREDIT_MEMO_PROCESSED, STATEMENTS, RECEIPTS, PAST_DUE, MISSING_CARD,
    ARCHIVED_PAID, HAULER_AGREEMENT_FORWARDED, OTHER, NO_INVOICE, DUPLICATE,
    OVERAGE, PAST_DUE_NOTIFIED, MISSING_CARD_NOTIFIED, NEEDS_REVIEW,
    UNKNOWN_HAULER, UNSUPPORTED_FORMAT, ERROR,
]


_label_id_cache: dict[str, str] = {}


def ensure_all() -> dict[str, str]:
    """Create any missing labels in the mailbox. Returns {name: id}."""
    existing = gmail_client.list_labels()
    for name in ALL:
        if name not in existing:
            log.info("creating gmail label", extra={"name": name})
            existing[name] = gmail_client.create_label(name)
    _label_id_cache.clear()
    _label_id_cache.update(existing)
    return existing


def id_for(name: str) -> str:
    if not _label_id_cache:
        _label_id_cache.update(gmail_client.list_labels())
    if name not in _label_id_cache:
        _label_id_cache[name] = gmail_client.create_label(name)
    return _label_id_cache[name]


def apply(message_id: str, names: list[str]) -> None:
    if not names:
        return
    ids = [id_for(n) for n in names]
    gmail_client.apply_labels(message_id, add=ids)


# --- final-label resolver for invoice / credit_memo paths ---

_PROCESSED_BY_SERVICE = {
    "dumpster": PROCESSED_DUMPSTER,
    "porta_potty": PROCESSED_PORTA_POTTY,
    "fencing": PROCESSED_FENCING,
    "unknown": PROCESSED_DUMPSTER,
}


def resolve_final(
    *,
    document_type: str,
    service_type: str,
    any_overage: bool,
    any_created: bool,
) -> list[str]:
    if not any_created:
        return [DUPLICATE]
    if document_type == "credit_memo":
        return [CREDIT_MEMO_PROCESSED]
    out = [_PROCESSED_BY_SERVICE.get(service_type, PROCESSED_DUMPSTER)]
    if any_overage:
        out.append(OVERAGE)
    return out
