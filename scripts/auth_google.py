#!/usr/bin/env python3
"""One-time OAuth: opens a browser, authorizes Gmail + Drive scopes for
ap@primedumpster.com, and writes credentials/google_token.json.

Prereq: place the OAuth client secret JSON (downloaded from Google Cloud Console,
project with Gmail API + Drive API enabled) at credentials/google_client_secret.json.

Usage (from repo root):
    python3 scripts/auth_google.py
"""
from __future__ import annotations

import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive.file",
]


def main() -> int:
    secret = Path("credentials/google_client_secret.json")
    if not secret.exists():
        print(f"missing {secret}; download the OAuth client JSON first.", file=sys.stderr)
        return 1
    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    out = Path("credentials/google_token.json")
    out.write_text(creds.to_json())
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
