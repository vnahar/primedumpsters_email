"""Gmail + Drive API access. Shared OAuth token."""
from __future__ import annotations

import base64
import email.mime.text
import io
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from bs4 import BeautifulSoup
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from .config import get_settings

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive.file",
]

LABEL_NAMES = [
    "ap-incoming", "ap-processed-dumpster-invoice", "ap-processed-porta-potty-invoice",
    "ap-processed-fencing-invoice", "ap-credit-memo-processed", "ap-statements",
    "ap-receipts", "ap-past-due", "ap-missing-card", "ap-archived-paid",
    "ap-hauler-agreement-forwarded", "ap-other", "ap-no-invoice", "ap-duplicate",
    "ap-overage", "ap-past-due-notified", "ap-missing-card-notified",
    "ap-needs-review", "ap-unknown-hauler", "ap-unsupported-format", "ap-error",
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
        """Best-effort hauler email: Reply-To if real, else From if real, else empty."""
        SAAS = {"intuit.com", "notification.intuit.com", "quickbooks.intuit.com",
                "servicecore.com", "authorize.net", "yourdocket.com", "docket.com",
                "mandrillapp.com", "stripe.com", "paypal.com"}
        def _extract(addr: str) -> tuple[str, str]:
            import re
            m = re.search(r"<([^>]+)>", addr or "")
            full = (m.group(1) if m else (addr or "")).strip()
            domain = full.split("@", 1)[1].lower() if "@" in full else ""
            return full, domain
        if self.reply_to:
            addr, dom = _extract(self.reply_to)
            if addr and dom not in SAAS:
                return addr
        addr, dom = _extract(self.from_addr)
        if addr and dom not in SAAS:
            return addr
        return ""

    @property
    def gmail_link(self) -> str:
        return f"https://mail.google.com/mail/u/0/#all/{self.message_id}" if self.message_id else ""


def _credentials() -> Credentials:
    settings = get_settings()
    creds = Credentials.from_authorized_user_file(str(settings.google_token_path), SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return creds


def gmail():
    return build("gmail", "v1", credentials=_credentials(), cache_discovery=False)


def drive():
    return build("drive", "v3", credentials=_credentials(), cache_discovery=False)


# --- gmail: list, fetch, label, forward ------------------------------------


def list_message_ids(query: str, max_results: int) -> list[str]:
    svc = gmail()
    out: list[str] = []
    page_token: str | None = None
    user = get_settings().gmail_user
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


def fetch_email(message_id: str) -> FetchedEmail:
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


_label_id_cache: dict[str, str] = {}


def list_labels() -> dict[str, str]:
    resp = gmail().users().labels().list(userId=get_settings().gmail_user).execute()
    return {lbl["name"]: lbl["id"] for lbl in resp.get("labels", []) or []}


def ensure_labels() -> dict[str, str]:
    existing = list_labels()
    for name in LABEL_NAMES:
        if name not in existing:
            existing[name] = gmail().users().labels().create(
                userId=get_settings().gmail_user,
                body={"name": name, "labelListVisibility": "labelShow",
                      "messageListVisibility": "show"},
            ).execute()["id"]
    _label_id_cache.clear()
    _label_id_cache.update(existing)
    return existing


def label_id(name: str) -> str:
    if not _label_id_cache:
        _label_id_cache.update(list_labels())
    if name not in _label_id_cache:
        _label_id_cache[name] = gmail().users().labels().create(
            userId=get_settings().gmail_user,
            body={"name": name, "labelListVisibility": "labelShow",
                  "messageListVisibility": "show"},
        ).execute()["id"]
    return _label_id_cache[name]


def apply_labels(message_id: str, names: list[str]) -> None:
    if not names:
        return
    gmail().users().messages().modify(
        userId=get_settings().gmail_user, id=message_id,
        body={"addLabelIds": [label_id(n) for n in names]},
    ).execute()


def forward(message: FetchedEmail, to: str, note: str = "") -> None:
    body = (
        (note + "\n\n---\n" if note else "")
        + f"From: {message.from_addr}\nSubject: {message.subject}\n\n"
        + (message.body_text or BeautifulSoup(message.body_html or "", "html.parser").get_text())
    )
    mime = email.mime.text.MIMEText(body)
    mime["To"] = to
    mime["Subject"] = f"Fwd: {message.subject}"
    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    gmail().users().messages().send(
        userId=get_settings().gmail_user, body={"raw": raw}
    ).execute()


# --- drive: upload to YYYY-MM subfolder ------------------------------------


def drive_upload(*, parent_folder_id: str, filename: str, mime_type: str, data: bytes) -> str:
    svc = drive()
    sub = _ensure_subfolder(svc, parent_folder_id, datetime.now(timezone.utc).strftime("%Y-%m"))
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=False)
    file = svc.files().create(
        body={"name": filename, "parents": [sub]},
        media_body=media, fields="id,webViewLink", supportsAllDrives=True,
    ).execute()
    return file.get("webViewLink", "")


def _ensure_subfolder(svc, parent_id: str, name: str) -> str:
    q = (f"'{parent_id}' in parents and name = '{name}' "
         "and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    resp = svc.files().list(
        q=q, fields="files(id,name)", supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute()
    files = resp.get("files", [])
    if files:
        return files[0]["id"]
    return svc.files().create(
        body={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
        fields="id", supportsAllDrives=True,
    ).execute()["id"]
