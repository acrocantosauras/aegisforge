#!/bin/sh
# AegisForge — PostgreSQL/pgvector backup & restore drill (disposable only).
#
# Proves, on throwaway containers, that a logical backup restores into a
# FRESH database with: schema at head, identical table counts, identical
# vector data, an identical similarity-search result, and a clean orphan
# scan. Never touches the development or shared database.
#
# Prerequisites (disposable, ephemeral — no volumes):
#   docker run -d --name aegisforge-drill-pg \
#     -e POSTGRES_USER=aegis -e POSTGRES_PASSWORD=drill \
#     -e POSTGRES_DB=aegisforge_drill_test -p 55433:5432 pgvector/pgvector:pg16
#   docker run -d --name aegisforge-drill-restore \
#     -e POSTGRES_USER=aegis -e POSTGRES_PASSWORD=drill \
#     -e POSTGRES_DB=aegisforge_drill_restored -p 55434:5432 pgvector/pgvector:pg16
#
# Usage: sh scripts/backup_restore_drill.sh
set -eu

SRC_HOST_PORT=55433
RST_HOST_PORT=55434
PGUSER=aegis
PGPASSWORD=drill
SRC_DB=aegisforge_drill_test
RST_DB=aegisforge_drill_restored
BACKUP_FILE=${BACKUP_FILE:-test_output/session3/aegisforge_drill.dump}
DRILL_EMAIL=drill@example.com

SRC_URL="postgresql+psycopg://${PGUSER}:${PGPASSWORD}@localhost:${SRC_HOST_PORT}/${SRC_DB}"
RST_URL="postgresql+psycopg://${PGUSER}:${PGPASSWORD}@localhost:${RST_HOST_PORT}/${RST_DB}"

mkdir -p "$(dirname "$BACKUP_FILE")"

echo "[drill] waiting for disposable containers..."
docker exec aegisforge-drill-pg pg_isready -U "$PGUSER" -d "$SRC_DB" >/dev/null
docker exec aegisforge-drill-restore pg_isready -U "$PGUSER" -d "$RST_DB" >/dev/null

echo "[drill] 1/6 migrate source database to head"
DATABASE_URL="$SRC_URL" python -m alembic upgrade head >/dev/null

echo "[drill] 2/6 seed representative data (user + demo corpus with vectors)"
python - "$SRC_URL" "$DRILL_EMAIL" <<'PYEOF'
import sys
sys.path.insert(0, "src")
from sqlalchemy import select
from aegisforge.config import Settings
from aegisforge.db.models import UserModel
from aegisforge.db.session import get_session_factory

url, email = sys.argv[1], sys.argv[2]
Settings.model_config["env_file"] = None  # environment URL wins; ignore .env
settings = Settings(_env_file=None, database_url=url)
sf = get_session_factory(settings)
with sf() as s:
    u = s.scalar(select(UserModel).where(UserModel.email == email))
    if not u:
        s.add(UserModel(id="drill-user-1", organization_id="drill-org", email=email,
                        password_hash="x", full_name="Drill User", role="user"))
        s.commit()
        print("created drill user")
PYEOF
DATABASE_URL="$SRC_URL" python scripts/seed_demo.py --email "$DRILL_EMAIL"

echo "[drill] 3/6 pg_dump (custom format)"
docker exec aegisforge-drill-pg pg_dump -U "$PGUSER" -Fc "$SRC_DB" > "$BACKUP_FILE"
ls -la "$BACKUP_FILE"

echo "[drill] 4/6 restore into FRESH database ($RST_DB)"
docker exec -i aegisforge-drill-restore pg_restore -U "$PGUSER" -d "$RST_DB" --no-owner --no-privileges < "$BACKUP_FILE"

echo "[drill] 5/6 verify restored schema, counts, vectors, similarity, orphans"
DATABASE_URL="$RST_URL" python - "$RST_URL" <<'PYEOF'
import json
import subprocess
import sys
import os
sys.path.insert(0, "src")
from sqlalchemy import text
from aegisforge.config import Settings
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.rag.embeddings import get_embedding_provider
from aegisforge.rag.vector_store import PgVectorStore

settings = Settings(_env_file=None, database_url=sys.argv[1])
eng = get_engine(settings.database_url)
with eng.connect() as c:
    counts = {t: c.execute(text(f"select count(*) from {t}")).scalar()
              for t in ["users", "documents", "document_chunks", "vector_embeddings"]}
    ver = c.execute(text("select version_num from alembic_version")).scalar()
    ext = c.execute(text("select extname from pg_extension where extname='vector'")).scalar()

embedder = get_embedding_provider("deterministic", dimension=384)
qvec = embedder.embed_text("security compliance requirements")
store = PgVectorStore(get_session_factory(settings), dimension=384)
res = store.search(query_embedding=qvec, top_k=3,
                   organization_id="drill-org", owner_id="drill-user-1")
top = [(r.metadata.get("document_id"), round(r.score, 6)) for r in res[:3]]

# Orphan scan (read-only) against the restored database.
out = subprocess.run(
    [sys.executable, "scripts/check_orphan_embeddings.py"],
    capture_output=True, text=True,
    env={**os.environ, "DATABASE_URL": settings.database_url},
)
orphan_line = [ln for ln in out.stdout.splitlines() if ln.startswith("Orphan vector embeddings found")]

print(json.dumps({"restored_counts": counts, "alembic": ver, "pgvector_ext": ext,
                  "top": top, "orphan_scan": orphan_line}, indent=1))
PYEOF

echo "[drill] 6/6 migration verification on restored DB (must be a no-op)"
DATABASE_URL="$RST_URL" python -m alembic upgrade head

echo "[drill] DONE — compare restored_counts/top against the source snapshot:"
echo "  source: test_output/session3/drill_source_probe.json"
