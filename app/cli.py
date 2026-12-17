import argparse
import getpass
import sys

from sqlalchemy.orm import Session

from app.auth import MIN_PASSWORD_LENGTH, hash_password
from app.config import Config
from app.db import SessionLocal, init_engine, run_migrations
from app.models import LoginSession, User


def reset_password(db: Session, username: str, new_password: str) -> None:
    """Set a new password, clear the lockout and invalidate all sessions."""
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Das Passwort muss mindestens {MIN_PASSWORD_LENGTH} Zeichen lang sein.")
    user = db.query(User).filter(User.username == username).one_or_none()
    if user is None:
        raise ValueError("Benutzer nicht gefunden.")
    user.password_hash = hash_password(new_password)
    user.failed_attempts = 0
    user.locked_until = None
    db.query(LoginSession).delete()
    db.commit()


def main(argv: list[str] | None = None) -> int:
    from app.main import DB_FILENAME  # avoid import cycle at module load

    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    rp = sub.add_parser("reset-password", help="Passwort eines Benutzers zurücksetzen")
    rp.add_argument("username")
    sub.add_parser("migrate", help="Datenbankmigrationen ausführen")
    args = parser.parse_args(argv)

    config = Config.from_env()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db_path = config.data_dir / DB_FILENAME
    run_migrations(db_path)
    if args.command == "migrate":
        print("Migrationen abgeschlossen.")
        return 0

    pw = getpass.getpass("Neues Passwort: ")
    if pw != getpass.getpass("Neues Passwort (Wiederholung): "):
        print("Die Passwörter stimmen nicht überein.", file=sys.stderr)
        return 1
    engine = init_engine(db_path)
    try:
        with SessionLocal() as db:
            reset_password(db, args.username, pw)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print("Passwort geändert; alle Sitzungen wurden beendet.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
