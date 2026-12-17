from app.models import AppSettings, NumberCounter
from app.numbering import allocate_number, format_number


def test_first_number_of_year(db):
    assert allocate_number(db, 2027) == (1, "2027-001")
    assert allocate_number(db, 2027) == (2, "2027-002")
    db.commit()
    assert db.get(NumberCounter, 2027).last_seq == 2


def test_start_seq_from_setup(db):
    s = db.get(AppSettings, 1)
    s.start_year, s.start_seq = 2026, 6
    db.commit()
    assert allocate_number(db, 2026)[1] == "2026-006"
    assert allocate_number(db, 2026)[1] == "2026-007"
    assert allocate_number(db, 2027)[1] == "2027-001"


def test_start_seq_ignored_once_counter_exists(db):
    assert allocate_number(db, 2026)[1] == "2026-001"
    s = db.get(AppSettings, 1)
    s.start_year, s.start_seq = 2026, 50
    db.commit()
    assert allocate_number(db, 2026)[1] == "2026-002"


def test_number_beyond_999(db):
    db.add(NumberCounter(year=2027, last_seq=999))
    db.commit()
    assert allocate_number(db, 2027) == (1000, "2027-1000")


def test_rollback_releases_number(db):
    assert allocate_number(db, 2027)[1] == "2027-001"
    db.rollback()
    assert allocate_number(db, 2027)[1] == "2027-001"


def test_format_number():
    assert format_number(2026, 7) == "2026-007"
    assert format_number(2026, 1234) == "2026-1234"
