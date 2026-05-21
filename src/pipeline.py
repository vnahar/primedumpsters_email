"""Stage 1-4 orchestration. See spec §1-4."""
from __future__ import annotations

from typing import Any

from . import db, gmail_client, drive_client, labels, openai_client, slack_client, zoho_client
from .config import get_settings
from .gmail_client import Attachment, FetchedEmail
from .hauler_match import match
from .logging_setup import get_logger

log = get_logger(__name__)


def process(message_id: str) -> None:
    settings = get_settings()
    log.info("process start", extra={"message_id": message_id})

    fetched = gmail_client.fetch_email(message_id)
    cleaned = fetched.cleaned_body
    has_attachments = bool(fetched.attachments)
    has_substance = has_attachments or len(cleaned) >= 200

    if not has_substance:
        labels.apply(message_id, [labels.NO_INVOICE])
        db.mark_done(message_id)
        log.info("no substance; labeled and skipped", extra={"message_id": message_id})
        return

    classification = _stage1_classify(fetched)
    db.save_classification(
        message_id, classification, classification.get("summary") or fetched.subject
    )
    email_type = classification.get("email_type", "other")
    is_urgent = bool(classification.get("is_urgent"))
    sender_type = classification.get("sender_type", "automated")

    handled = _switch_non_invoice(message_id, fetched, classification)
    if handled:
        db.mark_done(message_id)
        log.info("non-invoice path completed",
                 extra={"message_id": message_id, "email_type": email_type})
        return

    if email_type not in ("invoice", "credit_memo"):
        labels.apply(message_id, [labels.OTHER])
        slack_client.ap_automation(
            f":mailbox: Unhandled email_type={email_type} from {fetched.from_addr} "
            f"-- subject {fetched.subject!r}"
        )
        db.mark_done(message_id)
        return

    parse, drive_link, image_count = _stage2_parse(fetched)
    db.save_parse(message_id, parse, drive_link)

    if not parse.get("is_invoice_or_credit_memo", True):
        labels.apply(message_id, [labels.NO_INVOICE])
        db.mark_done(message_id)
        log.info("classified as invoice but parser disagreed",
                 extra={"message_id": message_id})
        return

    vendors = zoho_client.load_vendors_cache()
    hauler_candidate = (parse.get("hauler") or {}).get("name_normalized", "") or \
        classification.get("hauler_name", "")
    matched = match(hauler_candidate, vendors)

    extra_labels: list[str] = []
    if not matched.matched:
        extra_labels.append(labels.UNKNOWN_HAULER)

    overall_confidence = float(parse.get("overall_confidence") or 0)
    needs_review = overall_confidence < settings.confidence_threshold
    if needs_review:
        extra_labels.append(labels.NEEDS_REVIEW)

    document_type = parse.get("document_type", "invoice")
    service_type = parse.get("service_type", "unknown")

    created_ids, any_overage, any_created = _stage3_loop(
        parse=parse,
        classification=classification,
        matched_vendor_id=matched.vendor_id,
        drive_link=drive_link or "",
        document_type=document_type,
        is_urgent=is_urgent,
        needs_review=needs_review,
        matched=matched.matched,
        notes_summary=classification.get("summary", ""),
    )

    final_labels = labels.resolve_final(
        document_type=document_type,
        service_type=service_type,
        any_overage=any_overage,
        any_created=any_created,
    )
    labels.apply(message_id, final_labels + extra_labels)

    _stage4_hauler_payments_for_invoice(
        message_id=message_id,
        is_urgent=is_urgent,
        document_type=document_type,
        first_record_id=created_ids[0] if created_ids else None,
        hauler_name=matched.vendor_name,
        matched=matched.matched,
        subject=fetched.subject,
    )

    db.mark_done(message_id)
    log.info(
        "process complete",
        extra={
            "message_id": message_id,
            "document_type": document_type,
            "records": len(created_ids),
            "is_urgent": is_urgent,
        },
    )


# --- stages ----------------------------------------------------------------


def _stage1_classify(fetched: FetchedEmail) -> dict[str, Any]:
    cleaned = fetched.cleaned_body
    classification = openai_client.classify_email(
        subject=fetched.subject,
        from_addr=fetched.from_addr,
        attachment_filenames=[a.filename for a in fetched.attachments],
        cleaned_body=cleaned[:8000],
    )
    return classification


def _switch_non_invoice(
    message_id: str, fetched: FetchedEmail, classification: dict[str, Any]
) -> bool:
    settings = get_settings()
    email_type = classification.get("email_type", "other")
    is_urgent = bool(classification.get("is_urgent"))
    sender_type = classification.get("sender_type", "automated")
    referenced = (classification.get("referenced_invoice_number") or "").strip()

    if email_type == "hauler_agreement":
        if settings.hauler_agreement_forward_to:
            gmail_client.forward(fetched, settings.hauler_agreement_forward_to,
                                 note="Auto-forwarded by AP pipeline.")
        labels.apply(message_id, [labels.HAULER_AGREEMENT_FORWARDED])
        return True

    if email_type == "statement":
        labels.apply(message_id, [labels.STATEMENTS])
        return True

    if email_type == "receipt":
        labels.apply(message_id, [labels.RECEIPTS])
        return True

    if email_type == "paid_confirmation":
        labels.apply(message_id, [labels.ARCHIVED_PAID])
        return True

    if email_type == "other":
        labels.apply(message_id, [labels.OTHER])
        slack_client.ap_automation(
            f":grey_question: low-priority unknown email from {fetched.from_addr} -- "
            f"subject {fetched.subject!r}"
        )
        return True

    if email_type == "past_due":
        labels.apply(message_id, [labels.PAST_DUE, labels.PAST_DUE_NOTIFIED])
        slack_client.payments_team(
            f":hourglass: past-due notice from {fetched.from_addr}\n"
            f"> {classification.get('summary', fetched.subject)}\n"
            f"urgent={is_urgent}, sender_type={sender_type}, ref={referenced or 'n/a'}"
        )
        if is_urgent or sender_type == "real_person":
            _hauler_payments_for_referenced(
                classification=classification,
                fetched=fetched,
                referenced_invoice=referenced,
            )
        return True

    if email_type == "missing_card":
        labels.apply(message_id, [labels.MISSING_CARD, labels.MISSING_CARD_NOTIFIED])
        slack_client.payments_team(
            f":credit_card: missing/expired card flagged by {fetched.from_addr}\n"
            f"> {classification.get('summary', fetched.subject)}\n"
            f"ref={referenced or 'n/a'}"
        )
        _hauler_payments_for_referenced(
            classification=classification,
            fetched=fetched,
            referenced_invoice=referenced,
        )
        return True

    return False  # invoice / credit_memo -> caller continues


def _stage2_parse(fetched: FetchedEmail):
    settings = get_settings()
    pdfs: list[Attachment] = []
    images: list[Attachment] = []
    for att in fetched.attachments:
        mime = (att.mime_type or "").lower()
        name = (att.filename or "").lower()
        if mime == "application/pdf" or name.endswith(".pdf"):
            pdfs.append(att)
        elif mime.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".heic", ".webp")):
            images.append(att)

    drive_link: str | None = None
    if pdfs:
        att = pdfs[0]
        folder_id = settings.drive_hauler_invoices_folder_id  # spec §4 step 8 default
        drive_link = drive_client.upload(
            parent_folder_id=folder_id,
            filename=att.filename,
            mime_type=att.mime_type or "application/pdf",
            data=att.data,
        )

    parse = openai_client.parse_document(
        pdf_attachments=pdfs,
        image_attachments=images,
        body_text=fetched.cleaned_body if not pdfs and not images else None,
    )

    if parse.get("document_type") == "credit_memo" and pdfs:
        # re-home into Credit Memos folder
        att = pdfs[0]
        drive_link = drive_client.upload(
            parent_folder_id=settings.drive_credit_memos_folder_id,
            filename=att.filename,
            mime_type=att.mime_type or "application/pdf",
            data=att.data,
        )

    return parse, drive_link, len(pdfs) + len(images)


def _stage3_loop(
    *,
    parse: dict[str, Any],
    classification: dict[str, Any],
    matched_vendor_id: str,
    drive_link: str,
    document_type: str,
    is_urgent: bool,
    needs_review: bool,
    matched: bool,
    notes_summary: str,
) -> tuple[list[str], bool, bool]:
    settings = get_settings()
    status = (
        "Pending Review" if needs_review else
        ("Unknown Hauler" if not matched else "Auto-Processed")
    )
    notes = _compose_notes(parse, classification, notes_summary, status)
    line_items: list[dict[str, Any]] = parse.get("line_items") or []

    created_ids: list[str] = []
    any_overage = False
    any_created = False

    for line_item in line_items:
        if line_item.get("is_overage"):
            any_overage = True
        line_item_type = line_item.get("description_normalized", "other")
        vendor_invoice_number = (parse.get("vendor_invoice_number") or {}).get("value", "")

        existing: str | None
        if document_type == "credit_memo":
            existing = zoho_client.search_credit_memo(
                matched_vendor_id, vendor_invoice_number, line_item_type
            )
        else:
            existing = zoho_client.search_hauler_invoice(
                matched_vendor_id, vendor_invoice_number, line_item_type
            )
        if existing:
            log.info("dedup hit -- skipping create",
                     extra={"existing": existing, "line_item_type": line_item_type})
            continue

        if document_type == "credit_memo":
            payload = zoho_client.credit_memo_payload(
                parse, line_item,
                hauler_id=matched_vendor_id,
                drive_link=drive_link,
                status=status,
                notes=notes,
            )
            record_id = zoho_client.create_record(settings.zoho_module_credit_memo, payload)
        else:
            payload = zoho_client.hauler_invoice_payload(
                parse, line_item,
                hauler_id=matched_vendor_id,
                drive_link=drive_link,
                status=status,
                notes=notes,
            )
            record_id = zoho_client.create_record(settings.zoho_module_hauler_invoice, payload)
        created_ids.append(record_id)
        any_created = True

        tags = []
        if is_urgent:
            tags.append("Urgent")
        if line_item.get("is_overage"):
            tags.append("Overage")
        if tags:
            module = (
                settings.zoho_module_credit_memo if document_type == "credit_memo"
                else settings.zoho_module_hauler_invoice
            )
            zoho_client.apply_tags(module, record_id, tags)

    return created_ids, any_overage, any_created


def _stage4_hauler_payments_for_invoice(
    *,
    message_id: str,
    is_urgent: bool,
    document_type: str,
    first_record_id: str | None,
    hauler_name: str,
    matched: bool,
    subject: str,
) -> None:
    if not (is_urgent and document_type == "invoice"):
        return
    if not matched and not hauler_name:
        hauler_name = "Unknown Hauler"
    record_id = zoho_client.create_hauler_payment(
        hauler_name=hauler_name,
        hauler_invoice_id=first_record_id,
    )
    slack_client.payments_team(
        f":rotating_light: Urgent invoice -- new Hauler_Payments record `{record_id}`\n"
        f"hauler={hauler_name} subject={subject!r}"
    )


def _hauler_payments_for_referenced(
    *,
    classification: dict[str, Any],
    fetched: FetchedEmail,
    referenced_invoice: str,
) -> None:
    vendors = zoho_client.load_vendors_cache()
    matched = match(classification.get("hauler_name", ""), vendors)
    hauler_invoice_id: str | None = None
    if referenced_invoice and matched.matched:
        hauler_invoice_id = zoho_client.find_hauler_invoice_by_number(
            matched.vendor_id, referenced_invoice
        )
    record_id = zoho_client.create_hauler_payment(
        hauler_name=matched.vendor_name if matched.matched else
                    (classification.get("hauler_name") or "Unknown Hauler"),
        hauler_invoice_id=hauler_invoice_id,
    )
    slack_client.payments_team(
        f":rotating_light: new Hauler_Payments record `{record_id}`\n"
        f"trigger={classification.get('email_type')} "
        f"hauler={matched.vendor_name or classification.get('hauler_name')} "
        f"ref={referenced_invoice or 'n/a'} subject={fetched.subject!r}"
    )


def _compose_notes(
    parse: dict[str, Any],
    classification: dict[str, Any],
    summary: str,
    status: str,
) -> str:
    uncertain = parse.get("uncertain_fields") or []
    lines = [
        f"AP pipeline status: {status}",
        f"Classifier summary: {summary or classification.get('summary', '')}",
    ]
    if uncertain:
        lines.append(f"Uncertain fields: {', '.join(uncertain)}")
    if classification.get("urgency_reason"):
        lines.append(f"Urgency: {classification['urgency_reason']}")
    if parse.get("notes"):
        lines.append(f"Parser notes: {parse['notes']}")
    return "\n".join(lines)
