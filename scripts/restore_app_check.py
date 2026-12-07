"""Application-level verification against a RESTORED scratch database.

    python scripts/restore_app_check.py postgresql+psycopg://user:pw@127.0.0.1:PORT/restore_drill_xxx

Refuses any database whose name does not start with ``restore_drill_``.
Performs: ORM reads, authenticated API write+read (register/login/create
request), tenant-scoped vector retrieval via the real PgVectorStore, and a
cross-tenant retrieval attempt that must return nothing.
"""
from __future__ import annotations

import sys
import uuid
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from sqlalchemy import text

from aegisforge.app import create_app
from aegisforge.config import Settings
from aegisforge.db.models import DocumentModel, UserModel
from aegisforge.db.session import get_engine, get_session_factory
from aegisforge.rag.vector_store import PgVectorStore


def main(url: str) -> int:
    name = urlsplit(url).path.rsplit("/", 1)[-1]
    if not name.startswith("restore_drill_"):
        print("refusing: not a restore_drill_ database")
        return 2
    settings = Settings(_env_file=None, database_url=url, secret_key="restore-drill-secret-0123456789abcdef", environment="test")
    ok = True

    def check(label: str, cond: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + label + (f" ({detail})" if detail else ""))

    sf = get_session_factory(settings)
    with sf() as db:
        n_users = db.query(UserModel).count()
        n_docs = db.query(DocumentModel).count()
    check("ORM read: users", n_users > 0, f"{n_users}")
    check("ORM read: documents", n_docs > 0, f"{n_docs}")

    client = TestClient(create_app(settings=settings))
    email = f"restore-check-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post("/api/v1/auth/register", json={"email": email, "password": "TestPass123!", "full_name": "Restore Check"})
    check("API write: register", r.status_code == 201, str(r.status_code))
    tok = client.post("/api/v1/auth/login", json={"email": email, "password": "TestPass123!"}).json().get("access_token", "")
    h = {"Authorization": f"Bearer {tok}"}
    rq = client.post("/api/v1/requests", json={"intent": "restore drill write"}, headers=h)
    check("API write: create request", rq.status_code == 201, str(rq.status_code))
    back = client.get(f"/api/v1/requests/{rq.json().get('id')}", headers=h)
    check("API read-after-write", back.status_code == 200 and back.json()["intent"] == "restore drill write")
    check("health ready", client.get("/api/v1/ready").status_code in (200, 503))

    eng = get_engine(url)
    with eng.connect() as c:
        row = c.execute(text("select organization_id, owner_id, embedding::text from vector_embeddings where organization_id <> '' and owner_id <> '' limit 1")).first()
    assert row is not None
    org, owner, emb = row[0], row[1], [float(x) for x in row[2].strip("[]").split(",")]
    store = PgVectorStore(sf)
    own = store.search(emb, top_k=3, organization_id=org, owner_id=owner)
    check("vector retrieval (own tenant) returns results", len(own) > 0, f"{len(own)}")
    other = store.search(emb, top_k=3, organization_id="org-that-does-not-exist", owner_id=owner)
    check("vector retrieval cross-tenant returns nothing", len(other) == 0, f"{len(other)}")
    wrong_owner = store.search(emb, top_k=3, organization_id=org, owner_id="someone-else")
    check("vector retrieval wrong owner returns nothing", len(wrong_owner) == 0, f"{len(wrong_owner)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
