import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    data_dir: Path
    tz: str = "Europe/Berlin"

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=Path(os.environ.get("DATA_DIR", "/data")),
            tz=os.environ.get("TZ", "Europe/Berlin"),
        )