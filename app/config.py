import os
from dataclasses import dataclass
from pathlib import Path

DB_FILENAME = "rechnungstool.sqlite3"


@dataclass(frozen=True)
class Config:
    data_dir: Path
    tz: str = "Europe/Berlin"
    scheduler: bool = False  # nightly backup thread; on in production (`from_env`), off in tests

    @classmethod
    def from_env(cls) -> "Config":
        disabled = os.environ.get("RECHNUNGSTOOL_DISABLE_SCHEDULER", "").strip().lower()
        return cls(
            data_dir=Path(os.environ.get("DATA_DIR", "/data")),
            tz=os.environ.get("TZ", "Europe/Berlin"),
            scheduler=disabled not in ("1", "true", "yes", "on"),
        )
