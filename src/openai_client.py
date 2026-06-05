"""OpenAI calls: classify (text) + parse_document (multimodal PDF/image)."""
from __future__ import annotations

import base64
import io
import json
import logging
from typing import Any, Iterable

import pypdfium2
from openai import OpenAI
from PIL import Image

from .config import get_settings
from .google_clients import Attachment

log = logging.getLogger(__name__)

CLASSIFY_SYSTEM = """\
You are an AP triage assistant for a dumpster rental brokerage.
Classify the email below, detect urgency, and extract identifying info
that downstream automation will need.

Return ONLY valid JSON in this exact schema:

{
  "email_type": "hauler_agreement" | "invoice" | "credit_memo" | "statement"
              | "receipt" | "past_due" | "missing_card" | "paid_confirmation"
              | "other",
  "email_type_confidence": number,
  "sender_type": "automated" | "real_person",
  "is_urgent": boolean,
  "urgency_reason": string,
  "hauler_name": string,
  "referenced_invoice_number": string,
  "summary": string
}

Type definitions:
- hauler_agreement: a new vendor contract, onboarding form, service agreement
- invoice: a bill for services rendered, requesting payment
- credit_memo: a refund, credit, negative invoice, or adjustment
- statement: a periodic account summary listing multiple invoices/charges
- receipt: confirmation that a payment was received by the vendor
- past_due: overdue payment notice (may or may not contain a threat)
- missing_card: vendor flags missing/failed/expired payment info
- paid_confirmation: confirmation that a specific invoice is paid in full
- other: anything that doesn't fit

Sender_type:
- automated: no-reply address, templated body, generic subject, no named sender
- real_person: named sender, personalized subject, plain-language body,
  business-hours timing

Urgency criteria -- set is_urgent to TRUE only if BOTH:
  1. sender_type == "real_person", AND
  2. The hauler explicitly threatens at least one of: stop of service,
     account suspension, hold on new orders, service interruption.

Generic dunning ("payment is past due", "please remit"), automated reminders,
and routine collection language are NOT urgent. If unsure, set is_urgent to false.

If is_urgent is true, urgency_reason must briefly quote or paraphrase the
specific threat. Otherwise urgency_reason is "".

hauler_name: extract the hauler/vendor company name. Prefer sender domain or signature.
If unknown, return "".

referenced_invoice_number: if a specific invoice number is mentioned in the body
(e.g. "Your payment for INV-12345 failed"), return it. Otherwise "".

Return only the JSON object.
"""

PARSE_SYSTEM = """\
You are an accounts-payable assistant for a dumpster rental brokerage.
Extract structured data from the attached hauler document.

A single document may contain MULTIPLE billable line items -- e.g. a rental charge
plus an overage charge plus a fuel surcharge, all on one invoice. Extract each
line item separately so each can be reconciled independently.

The document may arrive as a PDF, as one or more images, or as text in the email body.
If multiple images or pages are provided, read them all together -- they represent
a single multi-page document.

Return ONLY valid JSON matching this exact schema:

{
  "is_invoice_or_credit_memo": boolean,
  "document_type": "invoice" | "credit_memo" | "statement" | "receipt" | "other",
  "service_type": "dumpster" | "porta_potty" | "fencing" | "unknown",
  "hauler": {
    "name_as_printed": string,
    "name_normalized": string,
    "address": {"city": string, "state": string, "zip": string,
                "street": string, "confidence": number},
    "email": string,
    "phone": string,
    "website": string,
    "confidence": number
  },
  "vendor_invoice_number": {"value": string, "confidence": number},
  "service_address_zip": {"value": string, "confidence": number, "source": string},
  "bill_date": {"value": string, "confidence": number},
  "due_date": {"value": string, "confidence": number},
  "line_items": [
    {"description": string, "description_normalized": string, "amount": number,
     "is_overage": boolean, "confidence": number}
  ],
  "total_amount": {"value": number, "currency": string, "confidence": number},
  "payment_methods_listed": string,
  "hauler_payment_link": string,
  "referenced_invoice_number": string,
  "statement_fields": {
    "statement_number": string,
    "balance_due": number,
    "statement_date": string
  },
  "receipt_fields": {
    "receipt_number": string,
    "transaction_reference_number": string,
    "check_or_ach_number": string,
    "credit_card_type": "Visa" | "MasterCard" | "Amex" | "Discovery" | "",
    "last_four_credit_card": string,
    "payment_date": string,
    "amount_paid": number
  },
  "notes": string,
  "overall_confidence": number,
  "uncertain_fields": [string]
}

Required: hauler.name_as_printed, vendor_invoice_number.value, service_address_zip.value,
bill_date.value, due_date.value, service_type, document_type, line_items (>=1),
total_amount.value.

Rules:
1. LINE ITEMS: each separately-billable charge is its own line_item:
   - "Rental 7 days" -> one line item
   - "Overage tonnage (1.2 tons over)" -> separate line item, is_overage=true
   - "Fuel surcharge" -> separate line item
   - "Environmental fee" -> separate line item
   - Combine purely cosmetic sub-lines (e.g. "Rental" + "Rental tax") into one.
   - Sum of all line_items[].amount should equal total_amount.value.
2. DESCRIPTION_NORMALIZED: short snake_case identifier from:
   rental | overage | delivery | pickup | fuel_surcharge | environmental_fee
   | administrative_fee | tax | credit | other
3. SERVICE TYPE: dumpster (roll-off, container); porta_potty (portable toilet,
   restroom trailer); fencing (temp fencing). unknown only if genuinely indeterminable.
4. IS_OVERAGE: true only for dumpster overage line items. Non-dumpster -> always false.
5. CREDIT MEMO vs INVOICE: document_type="credit_memo" if refund/credit/adjustment
   language. Amounts are POSITIVE numbers (the credit amount). referenced_invoice_number
   = the original invoice being credited.
6. AMOUNTS: numbers only, no symbols/commas (1234.56 not "$1,234.56").
7. DATES: MM/DD/YYYY. Partial/absent -> null.
8. SERVICE ADDRESS ZIP: prefer the ZIP at the service/delivery address. For multi-site
   invoices use the first service line's ZIP and note source. 5-digit or 9-digit OK.
9. HAULER NAME NORMALIZATION: strip suffixes (Inc., LLC, Corp.), normalize punctuation
   and casing. "A.B.C. Waste, LLC" -> "ABC Waste".
9a. HAULER ADDRESS: the hauler's own business address as printed in the invoice
    header / contact block / footer (NOT the customer service / delivery address).
    State is 2-letter USPS code; zip is 5-digit or 9-digit. If absent, leave the
    fields blank with confidence 0.
9b. HAULER CONTACT INFO (high-precision matching signals):
    - email: the hauler's own contact email printed on the invoice (header, footer,
      "Questions? email billing@haulercompany.com"). NOT the customer's email or
      the SaaS notifier (intuit, servicecore). If absent, leave blank.
    - phone: the hauler's phone number printed on the invoice. Format as digits
      only (strip spaces, dashes, parens). If absent, leave blank.
    - website: the hauler's own website printed on the invoice (e.g.
      "www.bwisanitation.com"). Strip http(s):// prefix. If absent, leave blank.
10. CONFIDENCE per field, 0-1. Any field below 0.85 -> uncertain_fields.
    overall_confidence = minimum across required fields.
11. DOCUMENT TYPE BRANCHES:
    - invoice: bill for services rendered. Fill line_items + total_amount.
      is_invoice_or_credit_memo = true.
    - credit_memo: refund / credit / adjustment. Amounts POSITIVE. line_items + total_amount.
      is_invoice_or_credit_memo = true.
    - statement: periodic account summary listing multiple invoices/charges.
      is_invoice_or_credit_memo = false.
      Populate statement_fields.statement_number (e.g. "STMT-3532-0", or just the
      document/account number printed at top), statement_fields.balance_due
      (the current outstanding balance, NOT a per-line amount), and
      statement_fields.statement_date.
      Also populate total_amount.value with the balance_due so the AP_Emails
      record's Amount_Due reflects what's owed.
      Leave line_items empty UNLESS the statement lists individual unpaid invoices
      worth capturing -- in that case include each invoice as a line item.
      due_date can be the statement's "pay by" date if printed.
    - receipt: confirmation that a payment was received.
      is_invoice_or_credit_memo = false.
      Populate receipt_fields with whatever payment metadata appears:
      receipt_number, transaction_reference_number, check_or_ach_number,
      credit_card_type (one of: Visa, MasterCard, Amex, Discovery -- or "" if not card),
      last_four_credit_card (4-digit string), payment_date, amount_paid.
      total_amount.value = amount_paid for consistency.
      vendor_invoice_number = the original invoice that was paid, if shown.
    - other: anything that doesn't fit. Only fill notes + hauler info.

12. Multiple distinct invoices in one PDF: set notes to "MULTIPLE_INVOICES: <N>"
    and extract from the first only.
13. DO NOT INVENT VALUES. Missing required field -> null value, 0 confidence,
    list in uncertain_fields. Leave statement_fields / receipt_fields empty
    object {} when not applicable.

Return only the JSON object.
"""

PARSE_USER_HINT = "Extract the JSON described in the system prompt from the attached document."

_client: OpenAI | None = None


def client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=get_settings().openai_api_key)
    return _client


def classify_email(
    *, subject: str, from_addr: str, attachment_filenames: list[str], cleaned_body: str
) -> dict[str, Any]:
    settings = get_settings()
    user = (
        f"Subject: {subject}\n"
        f"From: {from_addr}\n"
        f"Attachments: {', '.join(attachment_filenames) if attachment_filenames else '(none)'}\n"
        f"Body:\n{cleaned_body}\n"
    )
    resp = client().chat.completions.create(
        model=settings.openai_classify_model,
        timeout=settings.openai_classify_timeout,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": CLASSIFY_SYSTEM},
            {"role": "user", "content": user},
        ],
    )
    return json.loads(resp.choices[0].message.content or "{}")


def parse_document(
    *,
    pdf_attachments: list[Attachment],
    image_attachments: list[Attachment],
    body_text: str | None,
    subject: str = "",
    from_addr: str = "",
) -> dict[str, Any]:
    """Extract structured invoice/credit-memo/statement/receipt data.

    Always sends the email body text alongside any PDFs/images so body-only
    invoices and notification emails with the data inline get parsed.
    """
    settings = get_settings()
    parts: list[dict[str, Any]] = [{"type": "text", "text": PARSE_USER_HINT}]

    # Email context (subject, sender, body) always sent -- helps with classifier
    # misclassifications, body-only invoices, and disambiguates the document.
    body_parts = []
    if subject:
        body_parts.append(f"Email subject: {subject}")
    if from_addr:
        body_parts.append(f"Email from: {from_addr}")
    if body_text:
        body_parts.append(f"Email body:\n{body_text}")
    if body_parts:
        parts.append({"type": "text", "text": "\n\n".join(body_parts)})

    # PDFs (rasterized) + image attachments
    for att in pdf_attachments:
        for url in _pdf_to_image_urls(att.data):
            parts.append({"type": "image_url", "image_url": {"url": url, "detail": "high"}})
    for att in image_attachments:
        url = _image_attachment_to_url(att)
        if url:
            parts.append({"type": "image_url", "image_url": {"url": url, "detail": "high"}})

    resp = client().chat.completions.create(
        model=settings.openai_parse_model,
        timeout=settings.openai_parse_timeout,
        response_format={"type": "json_object"},
        max_completion_tokens=4000,
        messages=[
            {"role": "system", "content": PARSE_SYSTEM},
            {"role": "user", "content": parts},
        ],
    )
    return json.loads(resp.choices[0].message.content or "{}")


def _pdf_to_image_urls(pdf_bytes: bytes) -> Iterable[str]:
    pdf = pypdfium2.PdfDocument(io.BytesIO(pdf_bytes))
    try:
        for page in pdf:
            yield _pil_to_data_url(page.render(scale=2.0).to_pil(), "PNG", "image/png")
    finally:
        pdf.close()


def _image_attachment_to_url(att: Attachment) -> str | None:
    try:
        with Image.open(io.BytesIO(att.data)) as im:
            im = im.convert("RGB")
            return _pil_to_data_url(im, "JPEG", "image/jpeg")
    except Exception:
        log.warning("could not decode image attachment: %s", att.filename)
        return None


def _pil_to_data_url(im: Image.Image, fmt: str, mime: str) -> str:
    buf = io.BytesIO()
    im.save(buf, format=fmt, optimize=True)
    return f"data:{mime};base64,{base64.b64encode(buf.getvalue()).decode()}"
