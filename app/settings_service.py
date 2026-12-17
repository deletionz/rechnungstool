from sqlalchemy.orm import Session

from app.models import AppSettings


def get_settings(db: Session) -> AppSettings:
    """Return the single settings row (id=1), creating it with defaults."""
    settings = db.get(AppSettings, 1)
    if settings is None:
        settings = AppSettings(id=1)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings
