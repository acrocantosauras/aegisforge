#!/bin/bash
# Measure backup and restore timings on a DISPOSABLE PostgreSQL container with a
# synthetic dataset, to give RTO/RPO planning real numbers instead of guesses.
#
#   SCRATCH_CONTAINER=aegis-test-pg SCRATCH_USER=test ROWS=100000 bash scripts/dr_measure.sh
#
# Refuses to run unless SCRATCH_CONTAINER is set and the database it creates is
# named dr_measure_* (it is dropped and re-created). Never touches other databases.
set -euo pipefail
export MSYS_NO_PATHCONV=1  # Git Bash: keep container paths such as /tmp unrewritten
: "${SCRATCH_CONTAINER:?}" "${SCRATCH_USER:?}"
ROWS=${ROWS:-100000}
OUT=${OUT:-test_output/dr_measure}
SRC=dr_measure_src
DST=dr_measure_dst
mkdir -p "$OUT"
MWM=${MAINTENANCE_WORK_MEM:-}  # e.g. 512MB; empty = server default
q() { docker exec -e PGOPTIONS="${MWM:+-c maintenance_work_mem=$MWM}" "$SCRATCH_CONTAINER" psql -U "$SCRATCH_USER" -d "$1" -tAq -c "$2"; }
now() { date +%s.%N; }
dt() { python -c "print(round($2-$1,1))"; }

for db in "$SRC" "$DST" "${DST}_par"; do docker exec "$SCRATCH_CONTAINER" dropdb -U "$SCRATCH_USER" --if-exists --force "$db"; done
docker exec "$SCRATCH_CONTAINER" createdb -U "$SCRATCH_USER" "$SRC"
q "$SRC" "CREATE EXTENSION vector"
q "$SRC" "CREATE TABLE vector_embeddings (id varchar(64) primary key, organization_id varchar(64) not null, owner_id varchar(64) not null,
          content text not null, embedding vector(384) not null, metadata jsonb default '{}'::jsonb, created_at timestamptz default now())"
q "$SRC" "CREATE INDEX ON vector_embeddings (organization_id); CREATE INDEX ON vector_embeddings (owner_id)"
q "$SRC" "CREATE TABLE workflow_checkpoints (id varchar(64) primary key, workflow_id varchar(64), request_id varchar(64), organization_id varchar(64),
          user_id varchar(64), node_name varchar(64), state text, created_at timestamptz default now())"

t0=$(now)
q "$SRC" "INSERT INTO vector_embeddings (id, organization_id, owner_id, content, embedding)
          SELECT 'c'||g, 'org-'||(g%50), 'u-'||(g%500), repeat('synthetic chunk '||g||' ', 25),
                 (SELECT array_agg(random()::real) FROM generate_series(1,384) s WHERE g > -s)::vector(384)
          FROM generate_series(1,$ROWS) g"
q "$SRC" "INSERT INTO workflow_checkpoints SELECT 'k'||g, 'wf-'||(g%5000), 'req-'||(g%5000), 'org-'||(g%50), 'u', 'node', repeat('{\"state\":1}',50), now()
          FROM generate_series(1,$ROWS) g"
t1=$(now)
q "$SRC" "CREATE INDEX idx_vec_hnsw ON vector_embeddings USING hnsw (embedding vector_cosine_ops)"
t2=$(now)
size=$(q "$SRC" "select pg_database_size('$SRC')")

t3=$(now); docker exec "$SCRATCH_CONTAINER" pg_dump -U "$SCRATCH_USER" -Fc "$SRC" > "$OUT/src.dump"; t4=$(now)
dump_bytes=$(wc -c < "$OUT/src.dump")
docker exec "$SCRATCH_CONTAINER" createdb -U "$SCRATCH_USER" "$DST"
q "$DST" "CREATE EXTENSION vector"
t5=$(now); docker exec -i -e PGOPTIONS="${MWM:+-c maintenance_work_mem=$MWM}" "$SCRATCH_CONTAINER" pg_restore -U "$SCRATCH_USER" -d "$DST" --no-owner --exit-on-error < "$OUT/src.dump"; t6=$(now)
a=$(q "$SRC" "select count(*), md5(string_agg(id||embedding::text,'' order by id)) from vector_embeddings")
b=$(q "$DST" "select count(*), md5(string_agg(id||embedding::text,'' order by id)) from vector_embeddings")
[ "$a" = "$b" ] && match=true || match=false
# Parallel restore needs a file (pg_restore -j cannot read stdin): copy the dump into the container.
docker cp "$OUT/src.dump" "$SCRATCH_CONTAINER:/tmp/dr_src.dump" >/dev/null
docker exec "$SCRATCH_CONTAINER" dropdb -U "$SCRATCH_USER" --if-exists --force "${DST}_par" >/dev/null
docker exec "$SCRATCH_CONTAINER" createdb -U "$SCRATCH_USER" "${DST}_par"
q "${DST}_par" "CREATE EXTENSION vector"
t7=$(now); docker exec -e PGOPTIONS="${MWM:+-c maintenance_work_mem=$MWM}" "$SCRATCH_CONTAINER" pg_restore -U "$SCRATCH_USER" -d "${DST}_par" --no-owner --exit-on-error -j 4 /tmp/dr_src.dump; t8=$(now)
c=$(q "${DST}_par" "select count(*), md5(string_agg(id||embedding::text,'' order by id)) from vector_embeddings")
[ "$a" = "$c" ] && match_par=true || match_par=false
docker exec "$SCRATCH_CONTAINER" rm -f /tmp/dr_src.dump

cat > "$OUT/result.json" <<EOF
{"maintenance_work_mem": "${MWM:-server default}", "rows_vectors": $ROWS, "rows_checkpoints": $ROWS, "database_bytes": $size, "dump_bytes": $dump_bytes,
 "seed_seconds": $(dt $t0 $t1), "hnsw_build_seconds": $(dt $t1 $t2),
 "pg_dump_seconds": $(dt $t3 $t4), "pg_restore_seconds_incl_index_rebuild": $(dt $t5 $t6),
 "pg_restore_parallel4_seconds": $(dt $t7 $t8), "restored_vectors_identical": $match,
 "parallel_restored_vectors_identical": $match_par}
EOF
cat "$OUT/result.json"
rm -f "$OUT/src.dump"
for db in "$SRC" "$DST" "${DST}_par"; do docker exec "$SCRATCH_CONTAINER" dropdb -U "$SCRATCH_USER" --if-exists --force "$db"; done
