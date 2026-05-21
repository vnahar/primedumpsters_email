from __future__ import annotations

import base64
import io
import json
from typing import Any, Iterable

import pypdfium2
from openai import OpenAI
from PIL import Image

from .config import get_settings
from .gmail_client import Attachment
from .logging_setup import get_logger
from .prompts import (
    CLASSIFY_SYSTEM,
    PARSE_SYSTEM,
    PARSE_USER_HINT,
    classify_user,
)

log = get_logger(__name__)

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
    user_msg = classify_user(
        subject=subject,
        from_addr=from_addr,
        attachment_filenames=attachment_filenames,
        cleaned_body=cleaned_body,
    )
    resp = client().chat.completions.create(
        model=settings.openai_classify_model,
        timeout=settings.openai_classify_timeout,
        response_format={"type": "json_object"},
        temperature=0,
        messages=[
            {"role": "system", "content": CLASSIFY_SYSTEM},
            {"role": "user", "content": user_msg},
        ],
    )
    content = resp.choices[0].message.content or "{}"
    return json.loads(content)


def parse_document(
    *,
    pdf_attachments: list[Attachment],
    image_attachments: list[Attachment],
    body_text: str | None,
) -> dict[str, Any]:
    settings = get_settings()
    parts: list[dict[str, Any]] = [{"type": "text", "text": PARSE_USER_HINT}]
    for att in pdf_attachments:
        for url in _pdf_to_image_urls(att.data):
            parts.append({"type": "image_url", "image_url": {"url": url, "detail": "high"}})
    for att in image_attachments:
        url = _image_attachment_to_url(att)
        if url:
            parts.append({"type": "image_url", "image_url": {"url": url, "detail": "high"}})
    if body_text and not pdf_attachments and not image_attachments:
        parts.append({"type": "text", "text": f"Email body invoice:\n\n{body_text}"})

    resp = client().chat.completions.create(
        model=settings.openai_parse_model,
        timeout=settings.openai_parse_timeout,
        response_format={"type": "json_object"},
        temperature=0,
        max_tokens=2000,
        messages=[
            {"role": "system", "content": PARSE_SYSTEM},
            {"role": "user", "content": parts},
        ],
    )
    content = resp.choices[0].message.content or "{}"
    return json.loads(content)


def _pdf_to_image_urls(pdf_bytes: bytes) -> Iterable[str]:
    pdf = pypdfium2.PdfDocument(io.BytesIO(pdf_bytes))
    try:
        for page in pdf:
            pil_image = page.render(scale=2.0).to_pil()
            yield _pil_to_data_url(pil_image, "PNG", "image/png")
    finally:
        pdf.close()


def _image_attachment_to_url(att: Attachment) -> str | None:
    try:
        with Image.open(io.BytesIO(att.data)) as im:
            im = im.convert("RGB")
            return _pil_to_data_url(im, "JPEG", "image/jpeg")
    except Exception:
        log.warning("could not decode image attachment", extra={"filename": att.filename})
        return None


def _pil_to_data_url(im: Image.Image, fmt: str, mime: str) -> str:
    buf = io.BytesIO()
    im.save(buf, format=fmt, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return f"data:{mime};base64,{b64}"
