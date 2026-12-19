"""Umlaut-safe text search for the list pages.

Every word of the query must occur in at least one field (case-insensitive). Besides the plain
spelling, `ä/ö/ü/ß` also match their written-out forms `ae/oe/ue/ss` in either direction
("muel" finds "Müller", "straße" finds "Strasse").
"""

import unicodedata

MAX_QUERY = 100
_TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def _variants(text: str) -> tuple[str, str]:
    plain = unicodedata.normalize("NFC", text).casefold()
    return plain, plain.translate(_TRANSLIT)


def clean_query(raw: str | None) -> str:
    """Trimmed and bounded search text taken from the URL."""
    return (raw or "").strip()[:MAX_QUERY]


def matches(query: str, *fields: str | None) -> bool:
    words = query.split()
    if not words:
        return True
    haystacks = [v for f in fields if f for v in _variants(f)]
    return all(any(w in h for w in _variants(word) for h in haystacks) for word in words)
