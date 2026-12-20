"""Group Bambuddy archives by model (the archive page shows one card per model).

Same model = same normalized name (`print_name`, else the file name without its extensions;
casefold, whitespace collapsed). Failed, cancelled and aborted prints and the older duplicates
of a model are hidden by default; the newest completed archive is the default variant.
"""

import re
from dataclasses import dataclass, field

from app.bambuddy import ArchiveItem

BAD_STATUS = frozenset({"failed", "cancelled", "canceled", "aborted"})
_EXT = re.compile(r"(\.gcode)?\.3mf$|\.gcode$", re.IGNORECASE)


def model_key(item: ArchiveItem) -> str:
    name = item.print_name or (_EXT.sub("", item.filename) if item.filename else None) or item.name
    return " ".join(name.split()).casefold()


def is_ok(item: ArchiveItem) -> bool:
    return (item.status or "completed") not in BAD_STATUS


def _newest(item: ArchiveItem) -> tuple:
    return (item.created_at is not None, item.created_at.isoformat() if item.created_at else "", item.id)


@dataclass
class ArchiveGroup:
    key: str
    variants: list[ArchiveItem] = field(default_factory=list)  # newest first

    @property
    def default(self) -> ArchiveItem:
        return self.variants[0]

    @property
    def prints(self) -> int:
        """Number of prints: archives of the model, each counting its runs if it has any."""
        return sum(max(1, v.run_count or 0) for v in self.variants)


def group_archives(items: list[ArchiveItem]) -> list[ArchiveGroup]:
    """Groups of the usable archives, newest model first."""
    groups: dict[str, ArchiveGroup] = {}
    for item in sorted((i for i in items if is_ok(i)), key=_newest, reverse=True):
        groups.setdefault(model_key(item), ArchiveGroup(model_key(item))).variants.append(item)
    return sorted(groups.values(), key=lambda g: _newest(g.default), reverse=True)


def search_fields(item: ArchiveItem) -> tuple[str, ...]:
    return tuple(x for x in (item.name, item.print_name, item.filename) if x)
