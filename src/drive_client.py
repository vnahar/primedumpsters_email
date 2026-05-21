from __future__ import annotations

import io
from datetime import datetime, timezone

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from .config import get_settings

SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _credentials() -> Credentials:
    settings = get_settings()
    creds = Credentials.from_authorized_user_file(str(settings.google_token_path), SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
    return creds


def drive():
    return build("drive", "v3", credentials=_credentials(), cache_discovery=False)


def upload(
    *, parent_folder_id: str, filename: str, mime_type: str, data: bytes
) -> str:
    """Upload a file into parent_folder_id; return webViewLink."""
    svc = drive()
    sub = _ensure_subfolder(
        svc, parent_folder_id, datetime.now(timezone.utc).strftime("%Y-%m")
    )
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime_type, resumable=False)
    file = (
        svc.files()
        .create(
            body={"name": filename, "parents": [sub]},
            media_body=media,
            fields="id,webViewLink",
            supportsAllDrives=True,
        )
        .execute()
    )
    return file.get("webViewLink", "")


def _ensure_subfolder(svc, parent_id: str, name: str) -> str:
    q = (
        f"'{parent_id}' in parents and name = '{name}' "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    resp = (
        svc.files()
        .list(q=q, fields="files(id,name)", supportsAllDrives=True, includeItemsFromAllDrives=True)
        .execute()
    )
    files = resp.get("files", [])
    if files:
        return files[0]["id"]
    folder = (
        svc.files()
        .create(
            body={
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return folder["id"]
