"""Gap-free invoice numbers `JJJJ-NNN` (three digits, four from 1000 on), restarting each year."""

from sqlalchemy.orm import Session

from app.models import AppSettings, NumberCounter


def format_number(year: int, seq: int) -> str:
    return f"{year}-{seq:03d}"


def allocate_number(db: Session, year: int) -> tuple[int, str]:
    """Next number of `year` inside the running transaction (does not commit).

    The caller must hold the write lock (`app.db.lock_for_write`) so that no other transaction
    allocates concurrently; a rollback releases the number again, so no gap arises. The first
    number of the setup's start year is `start_seq`, of any other year 1.
    """
    counter = db.get(NumberCounter, year, populate_existing=True)
    if counter is None:
        settings = db.get(AppSettings, 1)
        start = settings.start_seq if settings is not None and settings.start_year == year else 1
        counter = NumberCounter(year=year, last_seq=max(start, 1) - 1)
        db.add(counter)
    counter.last_seq += 1
    db.flush()
    return counter.last_seq, format_number(year, counter.last_seq)
