from __future__ import annotations

import hashlib
from typing import Iterable


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_hash(
    from_addr: str,
    subject: str,
    internal_date_ms: int | str,
    attachment_bytes: Iterable[bytes] = (),
) -> str:
    h = hashlib.sha256()
    h.update((from_addr or "").strip().lower().encode())
    h.update(b"\x1f")
    h.update((subject or "").strip().lower().encode())
    h.update(b"\x1f")
    h.update(str(internal_date_ms or "").encode())
    h.update(b"\x1f")
    digests = sorted(_sha256_hex(blob) for blob in attachment_bytes)
    h.update("|".join(digests).encode())
    return h.hexdigest()[:10]
