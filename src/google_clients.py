"""Email data structures + Gmail API fetch + body cleaner."""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from .config import get_settings

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]


@dataclass
class Attachment:
    filename: str
    mime_type: str
    data: bytes


@dataclass
class FetchedEmail:
    message_id: str
    thread_id: str
    internal_date_ms: int
    from_addr: str
    to_addr: str
    subject: str
    body_text: str
    body_html: str
    reply_to: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    label_ids: list[str] = field(default_factory=list)
    snippet: str = ""

    @property
    def cleaned_body(self) -> str:
        return clean_body(self.body_html or self.body_text)

    @property
    def hauler_email(self) -> str:
        """Best-effort hauler email: Reply-To if real, else From if real, else empty.

        Excludes SaaS notifier domains AND Prime Dumpster's own internal
        addresses -- forwarded emails ("AP." <ap@primedumpster.com>,
        Nichole <nichole@primedumpster.com>) put a customer address in the
        From/Reply-To, which is never the hauler.

        Also validates the extracted value LOOKS like an email (has @, sane
        length) -- some notifiers (Square, SwipeSimple) put base64 reply
        tokens or empty <> tags in Reply-To that Zoho will reject.
        """
        EXCLUDE = {"intuit.com", "notification.intuit.com", "quickbooks.intuit.com",
                   "servicecore.com", "authorize.net", "yourdocket.com", "docket.com",
                   "mandrillapp.com", "stripe.com", "paypal.com", "ers-mail.com",
                   "primedumpster.com",
                   # Payment-processor / messaging-relay notifiers:
                   "squareup.com", "messaging.squareup.com", "reply2.squareup.com",
                   "swipesimple.com", "post.xero.com", "xero.com", "messages.xero.com",
                   "notifications.intuit.com", "billing.intuit.com",
                   "shopify.com", "shopifyemail.com"}

        def _extract(addr: str) -> tuple[str, str]:
            m = re.search(r"<([^>]+)>", addr or "")
            full = (m.group(1) if m else (addr or "")).strip()
            domain = full.split("@", 1)[1].lower() if "@" in full else ""
            return full, domain

        def _valid(addr: str, dom: str) -> bool:
            # Must contain @, be <= 100 chars (Zoho field limit), and not be
            # a SaaS notifier we have no use for.
            return bool(addr) and "@" in addr and len(addr) <= 100 and dom not in EXCLUDE

        if self.reply_to:
            addr, dom = _extract(self.reply_to)
            if _valid(addr, dom):
                return addr
        addr, dom = _extract(self.from_addr)
        if _valid(addr, dom):
            return addr
        return ""

    @property
    def gmail_link(self) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{self.message_id}" if self.message_id else ""


# --- Gmail API ------------------------------------------------------------


def _credentials() -> Credentials:
    s = get_settings()
    creds = Credentials.from_authorized_user_file(s.google_token_path, SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return creds


def gmail():
    return build("gmail", "v1", credentials=_credentials(), cache_discovery=False)


def list_message_ids(query: str, max_results: int = 25) -> list[str]:
    svc = gmail()
    user = get_settings().gmail_user
    out: list[str] = []
    page_token: str | None = None
    while len(out) < max_results:
        resp = (svc.users().messages().list(
            userId=user, q=query,
            maxResults=min(100, max_results - len(out)), pageToken=page_token,
        ).execute())
        for m in resp.get("messages", []) or []:
            out.append(m["id"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


def fetch_email(message_id: str) -> "FetchedEmail":
    svc = gmail()
    msg = svc.users().messages().get(
        userId=get_settings().gmail_user, id=message_id, format="full",
    ).execute()
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    body_text, body_html, attachments = _walk_parts(svc, message_id, msg["payload"])
    return FetchedEmail(
        message_id=msg["id"],
        thread_id=msg.get("threadId", ""),
        internal_date_ms=int(msg.get("internalDate", "0") or 0),
        from_addr=headers.get("from", ""),
        to_addr=headers.get("to", ""),
        subject=headers.get("subject", ""),
        body_text=body_text, body_html=body_html,
        reply_to=headers.get("reply-to", ""),
        attachments=attachments,
        label_ids=list(msg.get("labelIds", []) or []),
        snippet=msg.get("snippet", "") or "",
    )


def _walk_parts(svc, message_id: str, payload: dict[str, Any]):
    body_text = ""
    body_html = ""
    attachments: list[Attachment] = []

    def visit(part: dict[str, Any]) -> None:
        nonlocal body_text, body_html
        mime = part.get("mimeType", "")
        filename = part.get("filename") or ""
        body = part.get("body", {}) or {}
        if part.get("parts"):
            for child in part["parts"]:
                visit(child)
            return
        if filename:
            data = _read_part_data(svc, message_id, body)
            if data:
                attachments.append(Attachment(filename, mime, data))
            return
        data = _read_part_data(svc, message_id, body)
        if not data:
            return
        try:
            text = data.decode("utf-8", errors="replace")
        except Exception:
            return
        if mime == "text/plain" and not body_text:
            body_text = text
        elif mime == "text/html" and not body_html:
            body_html = text

    visit(payload)
    return body_text, body_html, attachments


def _read_part_data(svc, message_id: str, body: dict[str, Any]) -> bytes:
    if body.get("data"):
        return base64.urlsafe_b64decode(body["data"])
    att_id = body.get("attachmentId")
    if not att_id:
        return b""
    resp = svc.users().messages().attachments().get(
        userId=get_settings().gmail_user, messageId=message_id, id=att_id,
    ).execute()
    return base64.urlsafe_b64decode(resp["data"])


# --- body cleaner ---------------------------------------------------------


def clean_body(raw: str) -> str:
    """Strip HTML and noise markers but KEEP every line of substantive content.

    Earlier versions of this function broke at the first signature/quoted-reply
    marker (``--``, ``____``, ``====``, ``On ... wrote:``), which silently dropped
    the entire forwarded-message body for emails like:

        Customer Success Team
        Prime Dumpster, Inc.

        ---------- Forwarded message ---------
        From: <kubra.contact@casella.com>
        ...
        Amount Due: *$-340.32*

    Result: classify/parse never saw the real content. Now we pass the full
    body through to the LLMs and let them decide what's relevant.
    """
    if not raw:
        return ""
    text = raw
    if "<" in text and ">" in text:
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style", "head", "title", "meta"]):
            tag.decompose()
        text = soup.get_text("\n")
    # strip Gmail-style [image: ...] placeholders -- they're inline image
    # references that add token-noise without semantic content.
    text = re.sub(r"\[image:[^\]]*\]", "", text)
    # collapse 3+ blank lines so token count stays sane
    out = re.sub(r"\n{3,}", "\n\n", text)
    return out.strip()
