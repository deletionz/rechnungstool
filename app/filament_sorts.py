"""Filament sorts: one entry per brand/material/subtype/color (built from Bambuddy spools)."""


def _norm(part: str) -> str:
    return " ".join(part.split()).casefold()


def sort_key(brand: str, material: str, subtype: str, color: str) -> str:
    """Stable identity of a sort: each part stripped, inner whitespace collapsed, casefolded.

    Migration 0002 keeps a frozen copy of this normalization; keep both in step (tested).
    """
    return "|".join(_norm(p) for p in (brand, material, subtype, color))
