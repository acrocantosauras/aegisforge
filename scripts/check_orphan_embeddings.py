#!/usr/bin/env python
"""Detect -- and optionally remove -- orphan vector embeddings.

An *orphan* is a row in ``vector_embeddings`` whose metadata ``document_id``
does not match any row in ``documents`` (including empty/NULL linkage). These
are the residue of:

* a vector write that committed in its own transaction while the authoritative
  document/chunk commit later failed (the pre-fix ordering, where vector
  indexing committed first; ``ingest_and_store_document`` now commits the
  authoritative rows before indexing, closing that path), and
* rows created before document linkage was persisted in metadata.

Safety properties (deliberately conservative):

* **Dry-run by default.** Nothing is deleted unless ``--delete`` is passed.
* ``--delete`` additionally requires ``--yes`` (an explicit second signal).
* Each deletion is scoped by the row's own ``id`` + ``organization_id`` +
  ``owner_id`` -- it can never widen to another tenant or owner.
* All deletions run inside one transaction.
* This script never runs automatically; application startup never cleans
  anything.

Usage:
    python scripts/check_orphan_embeddings.py                 # report only
    python scripts/check_orphan_embeddings.py --delete --yes  # remove them
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from aegisforge.config import Settings
from aegisforge.db.session import get_engine

_SAMPLE_LIMIT = 20


def plan_deletions(
    orphans: list[dict[str, Any]],
    *,
    delete: bool,
    confirmed: bool,
) -> list[dict[str, Any]]:
    """Return the orphan rows that may be deleted.

    Pure and side-effect free so the destructive gate is unit-testable: rows
    are only returned when BOTH ``delete`` and ``confirmed`` are true.
    """
    if delete and confirmed:
        return list(orphans)
    return []


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Report or remove orphan vector embeddings (dry-run by default).",
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="Actually delete orphan rows (requires --yes).",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm deletion; without this, --delete is ignored.",
    )
    return parser.parse_args(argv)


def _find_orphans(connection: Any) -> list[dict[str, Any]]:
    from sqlalchemy import text

    rows = connection.execute(
        text(
            """
            SELECT v.id AS id,
                   v.organization_id AS organization_id,
                   v.owner_id AS owner_id,
                   COALESCE(v.metadata->>'document_id', '') AS document_id
            FROM vector_embeddings v
            LEFT JOIN documents d
                   ON d.id = v.metadata->>'document_id'
            WHERE d.id IS NULL
            ORDER BY v.organization_id, v.owner_id, v.id
            """
        )
    ).fetchall()
    return [
        {
            "id": r.id,
            "organization_id": r.organization_id,
            "owner_id": r.owner_id,
            "document_id": r.document_id,
        }
        for r in rows
    ]


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    settings = Settings()

    if not settings.database_url.startswith("postgresql"):
        print(
            "Not a PostgreSQL database: vector_embeddings only exists on the "
            "pgvector store. Nothing to check."
        )
        return 0

    engine = get_engine(settings.database_url)
    from sqlalchemy import text

    with engine.connect() as connection:
        try:
            orphans = _find_orphans(connection)
        except Exception as exc:  # table may not exist yet
            print(f"Could not scan vector_embeddings: {exc}", file=sys.stderr)
            return 1

    print(f"Orphan vector embeddings found: {len(orphans)}")
    for row in orphans[:_SAMPLE_LIMIT]:
        print(
            f"  id={row['id']} org={row['organization_id']} "
            f"owner={row['owner_id']} document_id={row['document_id']!r}"
        )
    if len(orphans) > _SAMPLE_LIMIT:
        print(f"  ... and {len(orphans) - _SAMPLE_LIMIT} more")

    to_delete = plan_deletions(orphans, delete=args.delete, confirmed=args.yes)
    if args.delete and not args.yes:
        print("Refusing to delete: --delete requires --yes. No rows removed.")
        return 0
    if not to_delete:
        print("Dry run: nothing removed.")
        return 0

    with engine.begin() as connection:
        for row in to_delete:
            connection.execute(
                text(
                    "DELETE FROM vector_embeddings "
                    "WHERE id = :id AND organization_id = :org AND owner_id = :owner"
                ),
                {"id": row["id"], "org": row["organization_id"], "owner": row["owner_id"]},
            )
    print(f"Deleted {len(to_delete)} orphan vector embedding(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
