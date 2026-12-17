#!/bin/sh
# Container entrypoint: prepare /data, migrate the database, start the app.
set -eu

DATA_DIR="${DATA_DIR:-/data}"

fail_not_writable() {
    cat >&2 <<EOF
FEHLER: $DATA_DIR ist nicht beschreibbar (UID $(id -u), GID $(id -g)).
Der Container laeuft als UID/GID 568. Das TrueNAS-Dataset (oder der Ordner) muss
diesem Benutzer gehoeren bzw. fuer ihn beschreibbar sein.
-> TrueNAS: Dataset > Permissions bearbeiten > Benutzer/Gruppe 568 (apps) setzen.

ERROR: $DATA_DIR is not writable (UID $(id -u), GID $(id -g)).
The container runs as UID/GID 568. The TrueNAS dataset (or host folder) must be
owned by, or writable for, that user.
-> TrueNAS: edit the dataset permissions and set user/group 568 (apps).
EOF
    exit 1
}

mkdir -p "$DATA_DIR/uploads" "$DATA_DIR/invoices/assets" "$DATA_DIR/backups" "$DATA_DIR/cache" \
    2>/dev/null || fail_not_writable

probe="$DATA_DIR/.write-test.$$"
if ! ( : > "$probe" ) 2>/dev/null; then
    fail_not_writable
fi
rm -f "$probe"

python -m app.cli migrate

exec uvicorn app.main:app_factory --factory \
    --host 0.0.0.0 --port 8000 \
    --proxy-headers --forwarded-allow-ips "*"