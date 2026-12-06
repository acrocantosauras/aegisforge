"""Move EXISTING users into organizations from an explicit, reviewed mapping.

    # 1. review (default: dry run, writes nothing except the optional report file)
    python scripts/migrate_users_to_orgs.py --database-url <url> --mapping map.json --report plan.json

    # 2. apply (explicit, named, all-or-nothing)
    python scripts/migrate_users_to_orgs.py --database-url <url> --mapping map.json \\
        --execute --confirm-database <db-name> --report applied.json

    # 3. undo
    python scripts/migrate_users_to_orgs.py --database-url <url> --rollback applied.json \\
        --execute --confirm-database <db-name>

Mapping file: JSON list of {"email": "...", "organization_id": "...", "role": "member|viewer|org_admin|org_owner"}.
org_owner/org_admin need --allow-elevated.  There is no "move everyone" option.
This script never reads DATABASE_URL implicitly and has not been run against the live development database.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from aegisforge.services import user_org_migration as mig


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--database-url", required=True)
    ap.add_argument("--mapping")
    ap.add_argument("--rollback", help="applied-report JSON produced by a previous --execute run")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--confirm-database", default="")
    ap.add_argument("--allow-elevated", action="store_true")
    ap.add_argument("--report", help="write the plan/result JSON here")
    args = ap.parse_args()

    if bool(args.mapping) == bool(args.rollback):
        print("Provide exactly one of --mapping or --rollback", file=sys.stderr)
        return 2
    db_name = os.path.basename(make_url(args.database_url).database or "")
    if args.execute and args.confirm_database != db_name:
        print(f"Refusing: --execute requires --confirm-database {db_name}", file=sys.stderr)
        return 2

    Session = sessionmaker(bind=create_engine(args.database_url))
    with Session() as db:
        if args.rollback:
            with open(args.rollback, encoding="utf-8") as fh:
                applied = json.load(fh).get("applied", [])
            if not args.execute:
                print(json.dumps({"dry_run": True, "would_attempt": len(applied)}))
                return 0
            out = mig.rollback(db, applied)
            print(json.dumps(out))
            return 0

        with open(args.mapping, encoding="utf-8") as fh:
            raw = json.load(fh)
        p = mig.plan(db, mig.normalize_mapping(raw), allow_elevated=args.allow_elevated)
        report = p.as_dict()
        report["dry_run"] = not args.execute
        if args.execute:
            report.update(mig.apply(db, p))
        if args.report:
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=2)
        print(json.dumps({"dry_run": report["dry_run"], "counts": report["counts"],
                          "applied_count": report.get("applied_count", 0),
                          "orphan_memberships": len(report["orphan_memberships"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
