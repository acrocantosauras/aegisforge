#!/bin/bash
# AegisForge PostgreSQL backup automation (LOCAL ONLY: this script never uploads anything).
#
# Default is a DRY RUN that prints exactly what would happen and writes nothing.
#
#   Dry run : PG_CONTAINER=aegisforge-postgres-1 PG_USER=aegisforge PG_DB=aegisforge \
#             bash scripts/backup_postgres.sh
#   Execute : same + EXECUTE=1  [BACKUP_DIR=...] [KEEP=7] [BACKUP_PASSPHRASE_FILE=/path/to/secret]
#
# What EXECUTE does:
#   1. pg_dump -Fc (read-only) from the container into BACKUP_DIR
#   2. verifies the archive parses (pg_restore --list) and records sha256
#   3. optionally encrypts (AES-256-CBC + PBKDF2 via openssl) using a passphrase FILE
#      (never an argument/env value, so it cannot appear in process lists or logs);
#      the plaintext dump is then removed
#   4. writes a manifest (json) with sizes, hashes and timings, and prunes to KEEP newest backups
#
# NOT provided here (deployment decisions): scheduling (cron/systemd/Kubernetes CronJob),
# off-host copy, key management/rotation, restore-test automation, failure alerting.
# See docs/production/backup-restore-runbook.md.
set -euo pipefail

: "${PG_CONTAINER:?set PG_CONTAINER}" "${PG_USER:?set PG_USER}" "${PG_DB:?set PG_DB}"
BACKUP_DIR=${BACKUP_DIR:-backups}
KEEP=${KEEP:-7}
EXECUTE=${EXECUTE:-0}
PASS_FILE=${BACKUP_PASSPHRASE_FILE:-}
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BASE="$BACKUP_DIR/${PG_DB}_${STAMP}"

case "$KEEP" in ''|*[!0-9]*) echo "KEEP must be a positive integer"; exit 2;; esac
[ "$KEEP" -ge 1 ] || { echo "KEEP must be >= 1"; exit 2; }
if [ -n "$PASS_FILE" ]; then
  [ -r "$PASS_FILE" ] || { echo "BACKUP_PASSPHRASE_FILE not readable"; exit 2; }
  [ -s "$PASS_FILE" ] || { echo "BACKUP_PASSPHRASE_FILE is empty"; exit 2; }
fi

echo "mode:       $([ "$EXECUTE" = 1 ] && echo EXECUTE || echo 'DRY RUN (nothing is written)')"
echo "source:     container=$PG_CONTAINER db=$PG_DB (read-only pg_dump)"
echo "target:     ${BASE}.dump$([ -n "$PASS_FILE" ] && echo '.enc')  (local directory: $BACKUP_DIR)"
echo "encryption: $([ -n "$PASS_FILE" ] && echo 'AES-256-CBC/PBKDF2, passphrase from file' || echo 'NONE (set BACKUP_PASSPHRASE_FILE; unencrypted backups must not leave the host)')"
echo "retention:  keep newest $KEEP backup(s) in $BACKUP_DIR"
echo "off-host:   NOT performed by this script"
docker exec "$PG_CONTAINER" pg_isready -U "$PG_USER" -d "$PG_DB" >/dev/null || { echo "FAIL: database not ready"; exit 3; }
echo "preflight:  database reachable"
[ "$EXECUTE" = 1 ] || { echo "dry run complete; re-run with EXECUTE=1 to create the backup"; exit 0; }

umask 077
mkdir -p "$BACKUP_DIR"
# Never leave a plaintext or partial backup behind if anything fails after this point.
SUCCESS=0
cleanup() {
  if [ "$SUCCESS" != 1 ]; then
    rm -f "${BASE}.dump" "${BASE}.dump.enc" "${BASE}.manifest.json"
    echo "FAILED: partial/plaintext backup files removed" >&2
  fi
}
trap cleanup EXIT
# Native (Windows) openssl cannot read MSYS-style paths; convert when cygpath exists.
PASS_ARG="$PASS_FILE"
if [ -n "$PASS_FILE" ] && command -v cygpath >/dev/null 2>&1; then PASS_ARG=$(cygpath -m "$PASS_FILE"); fi
t0=$(date +%s)
docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -Fc "$PG_DB" > "${BASE}.dump"
t1=$(date +%s)
[ -s "${BASE}.dump" ] || { echo "FAIL: empty dump"; rm -f "${BASE}.dump"; exit 4; }
toc=$(docker exec -i "$PG_CONTAINER" pg_restore --list < "${BASE}.dump" | wc -l)
[ "$toc" -gt 10 ] || { echo "FAIL: archive did not parse (toc=$toc)"; exit 4; }
plain_sha=$(sha256sum "${BASE}.dump" | cut -d' ' -f1)
plain_size=$(wc -c < "${BASE}.dump")
final="${BASE}.dump"
if [ -n "$PASS_FILE" ]; then
  openssl enc -aes-256-cbc -pbkdf2 -salt -in "${BASE}.dump" -out "${BASE}.dump.enc" -pass "file:$PASS_ARG"
  # prove the ciphertext decrypts to the same bytes before deleting the plaintext
  dec_sha=$(openssl enc -d -aes-256-cbc -pbkdf2 -in "${BASE}.dump.enc" -pass "file:$PASS_ARG" | sha256sum | cut -d' ' -f1)
  [ "$dec_sha" = "$plain_sha" ] || { echo "FAIL: encrypted backup does not decrypt to the original"; rm -f "${BASE}.dump.enc"; exit 5; }
  rm -f "${BASE}.dump"
  final="${BASE}.dump.enc"
fi
final_sha=$(sha256sum "$final" | cut -d' ' -f1)
cat > "${BASE}.manifest.json" <<EOF
{"created_utc":"$STAMP","database":"$PG_DB","file":"$(basename "$final")","encrypted":$([ -n "$PASS_FILE" ] && echo true || echo false),
 "plaintext_sha256":"$plain_sha","file_sha256":"$final_sha","plaintext_bytes":$plain_size,"toc_entries":$toc,"dump_seconds":$((t1-t0))}
EOF
echo "created:    $final ($(wc -c < "$final") bytes) toc=$toc sha256=$final_sha"

# retention: newest KEEP backups (by name, timestamps sort lexically) are kept
ls -1 "$BACKUP_DIR"/${PG_DB}_*.manifest.json 2>/dev/null | sort | head -n -"$KEEP" | while read -r old; do
  stem="${old%.manifest.json}"
  rm -f "$stem.dump" "$stem.dump.enc" "$old"
  echo "pruned:     $(basename "$stem")"
done
SUCCESS=1
echo "done"
