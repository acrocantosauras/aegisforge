#!/bin/bash
# AegisForge backup/restore verification (non-destructive to the source).
#
# SOURCE  : a running Postgres container, dumped READ-ONLY with pg_dump.
# TARGET  : a FRESH database inside a DISPOSABLE scratch container. The script
#           refuses to restore into anything but a database whose name starts
#           with "restore_drill_" on the scratch container.
#
# Usage: SRC_CONTAINER=aegisforge-postgres-1 SRC_USER=aegisforge SRC_DB=aegisforge \
#        SCRATCH_CONTAINER=aegis-test-pg SCRATCH_USER=test SCRATCH_PORT=5440 SCRATCH_PASSWORD=... \
#        bash scripts/backup_restore_verify.sh
set -euo pipefail

: "${SRC_CONTAINER:?}" "${SRC_USER:?}" "${SRC_DB:?}" "${SCRATCH_CONTAINER:?}" "${SCRATCH_USER:?}" "${SCRATCH_PORT:?}" "${SCRATCH_PASSWORD:?}"
OUT=${OUT:-test_output/restore_drill}
STAMP=$(date +%Y%m%d_%H%M%S)
RST_DB="restore_drill_${STAMP}"
DUMP="$OUT/${SRC_DB}_${STAMP}.dump"
mkdir -p "$OUT"
case "$RST_DB" in restore_drill_*) ;; *) echo "refusing target $RST_DB"; exit 2;; esac
[ "$SRC_CONTAINER" != "$SCRATCH_CONTAINER" ] || { echo "source and scratch must differ"; exit 2; }

psql_src() { docker exec "$SRC_CONTAINER" psql -U "$SRC_USER" -d "$SRC_DB" -tA -c "$1"; }
psql_rst() { docker exec "$SCRATCH_CONTAINER" psql -U "$SCRATCH_USER" -d "$RST_DB" -tA -c "$1"; }
step() { echo; echo "[drill $(date +%H:%M:%S)] $*"; }

step "1. backup: pg_dump -Fc of $SRC_DB (read-only)"
T0=$(date +%s)
docker exec "$SRC_CONTAINER" pg_dump -U "$SRC_USER" -Fc "$SRC_DB" > "$DUMP"
T1=$(date +%s)
echo "dump: $DUMP size=$(wc -c < "$DUMP") bytes duration=$((T1-T0))s sha256=$(sha256sum "$DUMP" | cut -d' ' -f1)"

step "2. integrity: pg_restore --list parses the archive"
docker exec -i "$SCRATCH_CONTAINER" pg_restore --list < "$DUMP" | wc -l | sed 's/^/toc entries: /'

step "3. restore into FRESH database $RST_DB"
docker exec "$SCRATCH_CONTAINER" createdb -U "$SCRATCH_USER" "$RST_DB"
T2=$(date +%s)
docker exec "$SCRATCH_CONTAINER" psql -U "$SCRATCH_USER" -d "$RST_DB" -qc 'CREATE EXTENSION IF NOT EXISTS vector' >/dev/null
docker exec -i "$SCRATCH_CONTAINER" pg_restore -U "$SCRATCH_USER" -d "$RST_DB" --no-owner --no-privileges --exit-on-error < "$DUMP"
T3=$(date +%s)
echo "restore duration=$((T3-T2))s"

step "4. migration revision (source vs restored)"
echo "source:   $(psql_src 'select version_num from alembic_version')"
echo "restored: $(psql_rst 'select version_num from alembic_version')"

step "5. extensions"
echo "source:   $(psql_src 'select string_agg(extname,$$,$$ order by extname) from pg_extension')"
echo "restored: $(psql_rst 'select string_agg(extname,$$,$$ order by extname) from pg_extension')"

step "6. schema/index/constraint/sequence fingerprints (must match)"
for q in \
  "select count(*) from information_schema.columns where table_schema='public'" \
  "select count(*) from pg_indexes where schemaname='public'" \
  "select count(*) from information_schema.table_constraints where table_schema='public'" \
  "select count(*) from information_schema.sequences where sequence_schema='public'"; do
  a=$(psql_src "$q"); b=$(psql_rst "$q")
  [ "$a" = "$b" ] && r=MATCH || r=MISMATCH
  echo "$r src=$a restored=$b :: $q"
done
a=$(psql_src "select md5(string_agg(table_name||'.'||column_name||':'||data_type, ',' order by table_name, column_name)) from information_schema.columns where table_schema='public'")
b=$(psql_rst "select md5(string_agg(table_name||'.'||column_name||':'||data_type, ',' order by table_name, column_name)) from information_schema.columns where table_schema='public'")
[ "$a" = "$b" ] && echo "MATCH column-definition md5 $a" || echo "MISMATCH column md5 src=$a restored=$b"

step "7. row counts per table (source vs restored)"
for t in $(psql_src "select tablename from pg_tables where schemaname='public' order by 1"); do
  a=$(psql_src "select count(*) from $t"); b=$(psql_rst "select count(*) from $t")
  [ "$a" = "$b" ] && r=MATCH || r=MISMATCH
  echo "$r $t src=$a restored=$b"
done

step "8. data checksum of key tables (md5 over ordered ids)"
for t in users requests documents document_chunks workflows audit_events; do
  a=$(psql_src "select md5(string_agg(id, ',' order by id)) from $t"); b=$(psql_rst "select md5(string_agg(id, ',' order by id)) from $t")
  [ "$a" = "$b" ] && echo "MATCH $t $a" || echo "MISMATCH $t src=$a restored=$b"
done

step "9. referential integrity: orphan scan on restored DB (expect 0 each)"
for q in \
  "select count(*) from document_chunks c left join documents d on d.id=c.document_id where d.id is null" \
  "select count(*) from tasks t left join requests r on r.id=t.request_id where r.id is null" \
  "select count(*) from workflow_checkpoints k left join workflows w on w.id=k.workflow_id where w.id is null" \
  "select count(*) from approval_requests a left join requests r on r.id=a.request_id where r.id is null" \
  "select count(*) from requests r left join users u on u.id=r.requested_by where u.id is null"; do
  echo "orphans=$(psql_rst "$q") :: $q"
done

step "10. vector data: pgvector table, HNSW index, identical vectors, identical similarity ranking"
a=$(psql_src "select count(*) from vector_embeddings"); b=$(psql_rst "select count(*) from vector_embeddings")
echo "vector_embeddings src=$a restored=$b"
a=$(psql_src "select md5(string_agg(id||embedding::text, '' order by id)) from vector_embeddings")
b=$(psql_rst "select md5(string_agg(id||embedding::text, '' order by id)) from vector_embeddings")
[ "$a" = "$b" ] && echo "MATCH vector md5 $a" || echo "MISMATCH vector md5 src=$a restored=$b"
echo "hnsw index on restored: $(psql_rst "select indexdef from pg_indexes where indexname='idx_vector_embeddings_embedding'")"
Q="select string_agg(id, ',' order by dist, id) from (select id, embedding <=> (select embedding from vector_embeddings order by id limit 1) as dist from vector_embeddings order by dist, id limit 5) t"
a=$(psql_src "$Q"); b=$(psql_rst "$Q")
[ "$a" = "$b" ] && echo "MATCH top-5 similarity ranking: $a" || echo "MISMATCH similarity src=$a restored=$b"
echo "tenant-scoped retrieval on restored DB (org of first row):"
psql_rst "select organization_id, count(*) from vector_embeddings group by 1 order by 2 desc limit 3"

echo
echo "RESTORED_DB=$RST_DB"
echo "$RST_DB" > "$OUT/last_restored_db.txt"
