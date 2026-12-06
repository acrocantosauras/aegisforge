"""Checkpoint retention cleanup (dry-run by default).

    python scripts/checkpoint_cleanup.py --database-url postgresql+psycopg://...            # dry run
    python scripts/checkpoint_cleanup.py --database-url ... --execute --confirm-database NAME

Safety:
* --database-url is REQUIRED (the script never reads DATABASE_URL implicitly).
* --execute additionally requires --confirm-database <name> equal to the database name,
  so a destructive run is always a deliberate, named act.
* Protected rows (active jobs, non-terminal requests) are never deleted; see
  ``aegisforge.workflows.checkpoint_retention`` for the exact policy.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from aegisforge.workflows.checkpoint_retention import RetentionPolicy, plan_cleanup, run_cleanup


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--database-url", required=True)
    ap.add_argument("--execute", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--confirm-database", default="", help="database name; required with --execute")
    ap.add_argument("--orphan-grace-days", type=int, default=7)
    ap.add_argument("--terminal-retention-days", type=int, default=30)
    ap.add_argument("--batch-size", type=int, default=500)
    ap.add_argument("--max-batches", type=int, default=100)
    args = ap.parse_args()

    db_name = os.path.basename(make_url(args.database_url).database or "")
    if args.execute and args.confirm_database != db_name:
        print(f"Refusing: --execute requires --confirm-database {db_name}", file=sys.stderr)
        return 2

    policy = RetentionPolicy(args.orphan_grace_days, args.terminal_retention_days, args.batch_size, args.max_batches)
    Session = sessionmaker(bind=create_engine(args.database_url))
    with Session() as db:
        before = plan_cleanup(db, policy)
        print("BEFORE", json.dumps(before.as_dict()))
        report = run_cleanup(db, policy, dry_run=not args.execute)
        print("RESULT", json.dumps(report.as_dict()))
        if args.execute:
            after = plan_cleanup(db, policy)
            print("AFTER ", json.dumps(after.as_dict()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
