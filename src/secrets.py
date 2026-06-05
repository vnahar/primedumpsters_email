"""Fetch API keys from Zoho Functions at runtime."""
from __future__ import annotations

import httpx

from .config import get_settings

_ZAPIKEY = "1003.7568d9178da5de5a4cf8b4a21aa9dc40.2569534546fa7b0f1ac5adad31afd154"


def get_openai_key() -> str:
    resp = httpx.get(
        "https://www.zohoapis.com/crm/v7/functions/get_api_key/actions/execute",
        params={"auth_type": "apikey", "zapikey": _ZAPIKEY},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["details"]["output"]


def ensure_openai_key() -> None:
    """Set OPENAI_API_KEY in the environment if not already set."""
    import os
    if not os.environ.get("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = get_openai_key()
