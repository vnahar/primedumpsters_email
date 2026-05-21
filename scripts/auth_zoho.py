#!/usr/bin/env python3
"""One-time Zoho self-client setup.

Steps (run by an admin in Zoho):
  1. Go to https://api-console.zoho.com -> create a "Self Client".
  2. Generate a grant code with scopes:
       ZohoCRM.modules.ALL, ZohoCRM.settings.modules.READ
     (set 10 minutes Time Duration and choose your CRM org).
  3. Run:
       python3 scripts/auth_zoho.py \\
           --client-id <ZOHO_CLIENT_ID> \\
           --client-secret <ZOHO_CLIENT_SECRET> \\
           --grant-code <ZOHO_GRANT_CODE> \\
           [--accounts-url https://accounts.zoho.com]
  4. The refresh_token printed here goes into .env as ZOHO_REFRESH_TOKEN.

The refresh token never expires (Zoho v6 self-client).
"""
from __future__ import annotations

import argparse
import json
import sys

import httpx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--client-id", required=True)
    ap.add_argument("--client-secret", required=True)
    ap.add_argument("--grant-code", required=True)
    ap.add_argument("--accounts-url", default="https://accounts.zoho.com")
    args = ap.parse_args()

    resp = httpx.post(
        f"{args.accounts_url}/oauth/v2/token",
        data={
            "code": args.grant_code,
            "client_id": args.client_id,
            "client_secret": args.client_secret,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if resp.status_code >= 400:
        print(f"zoho returned {resp.status_code}: {resp.text}", file=sys.stderr)
        return 1
    body = resp.json()
    print(json.dumps(body, indent=2))
    if "refresh_token" in body:
        print(f"\nPaste this into .env as ZOHO_REFRESH_TOKEN:\n  {body['refresh_token']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
