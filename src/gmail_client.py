from __future__ import annotations

import base64
import email.mime.text
import email.utils
from dataclasses import dataclass, field
from typing import Any

from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from .config import get_settings
from .logging_setup import get_logger

log = get_logger(__name__)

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
    attachments: list[Attachment] = field(default_factory=list)
    label_ids: list[str] = field(default_factory=list)
    snippet: str = ""

    @property
    def cleaned_body(self) -> str:
        return clean_body(self.body_html or self.body_text)


def _credentials() -> Credentials:
    settings = get_settings()
    creds = Credentials.from_authorized_user_file(str(settings.google_token_path), SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return creds


def gmail():
    return build("gmail", "v1", credentials=_credentials(), cache_discovery=False)


def list_message_ids(query: str, max_results: int) -> list[str]:
    svc = gmail()
    out: list[str] = []
    page_token: str | None = None
    settings = get_settings()
    user = settings.gmail_user
    while len(out) < max_results:
        resp = (
            svc.users()
            .messages()
            .list(
                userId=user,
                q=query,
                maxResults=min(100, max_results - len(out)),
                pageToken=page_token,
            )
            .execute()
        )
        for m in resp.get("messages", []) or []:
            out.append(m["id"])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return out


def fetch_email(message_id: str) -> FetchedEmail:
    svc = gmail()
    msg = (
        svc.users()
        .messages()
        .get(userId=get_settings().gmail_user, id=message_id, format="full")
        .execute()
    )
    headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
    body_text, body_html, attachments = _walk_parts(svc, message_id, msg["payload"])
    return FetchedEmail(
        message_id=msg["id"],
        thread_id=msg.get("threadId", ""),
        internal_date_ms=int(msg.get("internalDate", "0") or 0),
        from_addr=headers.get("from", ""),
        to_addr=headers.get("to", ""),
        subject=headers.get("subject", ""),
        body_text=body_text,
        body_html=body_html,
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
                attachments.append(Attachment(filename=filename, mime_type=mime, data=data))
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
    resp = (
        svc.users()
        .messages()
        .attachments()
        .get(userId=get_settings().gmail_user, messageId=message_id, id=att_id)
        .execute()
    )
    return base64.urlsafe_b64decode(resp["data"])


def clean_body(raw: str) -> str:
    if not raw:
        return ""
    text = raw
    if "<" in text and ">" in text:
        soup = BeautifulSoup(text, "html.parser")
        for tag in soup(["script", "style", "head", "title", "meta"]):
            tag.decompose()
        text = soup.get_text("\n")
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(">"):
            continue
        if stripped.startswith(("--", "____", "====")):
            break
        if stripped.lower().startswith(("on ", "from:")) and "wrote:" in stripped.lower():
            break
        lines.append(line)
    out = "\n".join(lines)
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out.strip()


# --- labels ---


def list_labels() -> dict[str, str]:
    """Return {name: id} for all labels in the user's mailbox."""
    svc = gmail()
    resp = svc.users().labels().list(userId=get_settings().gmail_user).execute()
    return {lbl["name"]: lbl["id"] for lbl in resp.get("labels", []) or []}


def create_label(name: str) -> str:
    svc = gmail()
    body = {
        "name": name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    resp = (
        svc.users().labels().create(userId=get_settings().gmail_user, body=body).execute()
    )
    return resp["id"]


def apply_labels(message_id: str, add: list[str] = (), remove: list[str] = ()) -> None:
    if not add and not remove:
        return
    svc = gmail()
    svc.users().messages().modify(
        userId=get_settings().gmail_user,
        id=message_id,
        body={"addLabelIds": list(add), "removeLabelIds": list(remove)},
    ).execute()


def forward(message: FetchedEmail, to: str, note: str = "") -> None:
    """Forward an email as a new message with the original body inline."""
    body = (
        (note + "\n\n---\n" if note else "")
        + f"From: {message.from_addr}\n"
        + f"Subject: {message.subject}\n\n"
        + (message.body_text or BeautifulSoup(message.body_html or "", "html.parser").get_text())
    )
    mime = email.mime.text.MIMEText(body)
    mime["To"] = to
    mime["Subject"] = f"Fwd: {message.subject}"
    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    gmail().users().messages().send(
        userId=get_settings().gmail_user, body={"raw": raw}
    ).execute()
