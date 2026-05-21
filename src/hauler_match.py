from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from rapidfuzz import fuzz

from .config import get_settings

_SUFFIX_RE = re.compile(
    r"\b(inc|llc|corp|ltd|co|company|services?|waste|hauling)\b",
    re.IGNORECASE,
)
_PUNCT_RE = re.compile(r"[.,&'\"\-]")


def normalize(s: str) -> str:
    if not s:
        return ""
    s = s.lower()
    s = _PUNCT_RE.sub("", s)
    s = _SUFFIX_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


@dataclass
class Match:
    vendor_id: str
    vendor_name: str
    score: float
    matched: bool
    best_guess: str | None = None


def match(candidate: str, vendors: list[dict[str, Any]]) -> Match:
    """Replicates spec §5 matching: exact normalized then token-set ratio >= threshold."""
    settings = get_settings()
    cand = normalize(candidate)
    unknown_id = settings.unknown_hauler_id

    if not cand:
        return Match(unknown_id, "Unknown Hauler", 0.0, False, None)

    # exact normalized
    for v in vendors:
        if normalize(v.get("name", "")) == cand:
            return Match(v["id"], v.get("name", ""), 1.0, True)

    best: dict[str, Any] | None = None
    best_score = 0.0
    for v in vendors:
        score = fuzz.token_set_ratio(normalize(v.get("name", "")), cand) / 100.0
        if score > best_score:
            best_score = score
            best = v
    if best and best_score >= settings.hauler_fuzzy_threshold:
        return Match(best["id"], best.get("name", ""), best_score, True)
    return Match(
        unknown_id,
        "Unknown Hauler",
        best_score,
        False,
        best.get("name") if best else None,
    )
