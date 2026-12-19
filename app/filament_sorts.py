"""Filament sorts: one entry per brand/material/subtype/color (built from Bambuddy spools)."""

import logging
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.bambuddy import BambuddyClient, BambuddyError, Spool
from app.models import FilamentSort
from app.settings_service import get_settings

log = logging.getLogger(__name__)


def _norm(part: str) -> str:
    return " ".join(part.split()).casefold()


def sort_key(brand: str, material: str, subtype: str, color: str) -> str:
    """Stable identity of a sort: each part stripped, inner whitespace collapsed, casefolded.

    Migration 0002 keeps a frozen copy of this normalization; keep both in step (tested).
    """
    return "|".join(_norm(p) for p in (brand, material, subtype, color))


@dataclass(frozen=True)
class SortSummary:
    key: str
    brand: str
    material: str
    subtype: str
    color: str
    rgba: str | None
    price_per_kg: Decimal | None
    price_mismatch: bool
    remaining_g: int
    spool_count: int


def _order(brand: str, material: str, color: str) -> tuple[str, str, str]:
    return brand.casefold(), material.casefold(), color.casefold()


def build_sorts(spools: list[Spool]) -> list[SortSummary]:
    """Group spools into sorts. Price = highest price of any spool (archived included); stock
    and spool count only count non-archived spools."""
    groups: dict[str, list[Spool]] = {}
    for sp in spools:
        color = sp.color_name or sp.rgba or ""
        groups.setdefault(sort_key(sp.brand, sp.material, sp.subtype, color), []).append(sp)
    out = []
    for key, group in groups.items():
        first = group[0]
        prices = {sp.cost_per_kg for sp in group if sp.cost_per_kg}
        active = [sp for sp in group if not sp.archived]
        remaining = sum(
            max(Decimal(0), Decimal(sp.label_weight or 0) - sp.weight_used) for sp in active
        )
        out.append(SortSummary(
            key=key, brand=first.brand, material=first.material, subtype=first.subtype,
            color=first.color_name or first.rgba or "",
            rgba=next((sp.rgba for sp in group if sp.rgba), None),
            price_per_kg=max(prices) if prices else None,
            price_mismatch=len(prices) > 1,
            remaining_g=max(0, math.floor(remaining)),
            spool_count=len(active),
        ))  # fmt: skip
    out.sort(key=lambda s: _order(s.brand, s.material, s.color))
    return out


def _naive(now: datetime) -> datetime:
    """The app stores local wall time without tzinfo; aware values go to the app's zone first."""
    if now.tzinfo is None:
        return now
    try:
        zone = ZoneInfo(clock._default_tz)
    except (ZoneInfoNotFoundError, ValueError):
        return now.astimezone().replace(tzinfo=None)
    return now.astimezone(zone).replace(tzinfo=None)


def sync_sorts(db: Session, client: BambuddyClient, now: datetime) -> str | None:
    """Mirror the Bambuddy spool inventory into `source="bambuddy"` sorts (local sorts are never
    touched). Returns None on success, else the failure reason (stored as sync note); on failure
    all sorts stay as they were."""
    now = _naive(now)
    settings = get_settings(db)
    try:
        summaries = build_sorts(client.list_spools(include_archived=True))
    except BambuddyError as exc:
        settings.filament_sync_note = str(exc)
        db.commit()
        return str(exc)
    existing = {
        row.key: row
        for row in db.scalars(select(FilamentSort).where(FilamentSort.source == "bambuddy"))
    }
    seen = set()
    for s in summaries:
        seen.add(s.key)
        row = existing.get(s.key)
        if row is None:
            row = FilamentSort(key=s.key, source="bambuddy")
            db.add(row)
        row.brand, row.material, row.subtype, row.color = s.brand, s.material, s.subtype, s.color
        row.rgba = s.rgba
        row.price_per_kg = s.price_per_kg
        row.price_mismatch = s.price_mismatch
        row.remaining_g = max(0, s.remaining_g)
        row.spool_count = s.spool_count
        row.stale = False
        row.synced_at = now
    for key, row in existing.items():
        if key not in seen:
            row.stale = True  # price stays: articles keep pricing with it
    settings.filament_sync_note = None
    settings.filament_synced_at = now
    db.commit()
    return None


def ensure_fresh_sorts(
    db: Session, client: BambuddyClient | None, now: datetime, max_age_s: int = 300
) -> str | None:
    """Sync when the last successful sync is older than `max_age_s`, unless Bambuddy is in its
    failure pause (or already failed in this request). Returns the hint to show, if any."""
    settings = get_settings(db)
    stored = settings.filament_sync_note
    if client is None:
        return stored
    last = settings.filament_synced_at
    if last is not None and 0 <= (_naive(now) - last).total_seconds() < max_age_s:
        return stored
    if client.last_error is not None:
        return stored or str(client.last_error)
    paused = client.spools_paused()
    if paused is not None:
        return stored or paused
    return sync_sorts(db, client, now)


def selectable_sorts(db: Session) -> list[FilamentSort]:
    """Bambuddy sorts (stale ones too) plus local sorts whose key no Bambuddy sort has."""
    rows = list(db.scalars(select(FilamentSort)))
    bambuddy_keys = {r.key for r in rows if r.source == "bambuddy"}
    chosen = [r for r in rows if r.source == "bambuddy" or r.key not in bambuddy_keys]
    chosen.sort(key=lambda r: _order(r.brand, r.material, r.color))
    return chosen


def find_sort(db: Session, key: str) -> FilamentSort | None:
    """The sort for a key: the Bambuddy one if there is one, else the local one."""
    rows = {
        r.source: r for r in db.scalars(select(FilamentSort).where(FilamentSort.key == key))
    }
    return rows.get("bambuddy") or rows.get("local")


def low_sorts(db: Session, threshold_g: int) -> list[FilamentSort]:
    """Selectable sorts with stock below the threshold (only ones that have spools, or local)."""
    return [
        r
        for r in selectable_sorts(db)
        if not r.stale
        and (r.spool_count > 0 or r.source == "local")
        and r.remaining_g is not None
        and r.remaining_g < threshold_g
    ]
