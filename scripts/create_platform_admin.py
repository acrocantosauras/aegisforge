"""Create (or promote) a platform admin. Run by an operator with DB access.

    DATABASE_URL=postgresql+psycopg://... python scripts/create_platform_admin.py admin@example.com "Full Name"

The password is read from AEGISFORGE_ADMIN_PASSWORD or prompted (never passed as
an argument, never printed).  Platform admins provision organizations and owner
invitations; they live in their own 'platform' organization and have no implicit
access to tenant data through tenant-scoped endpoints.
"""
from __future__ import annotations

import getpass
import os
import sys
import uuid

from aegisforge.auth.roles import PLATFORM_ADMIN
from aegisforge.auth.security import hash_password
from aegisforge.config import get_settings
from aegisforge.db.models import UserModel
from aegisforge.db.session import get_session_factory


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    email, full_name = sys.argv[1].lower(), sys.argv[2]
    password = os.environ.get("AEGISFORGE_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    if len(password) < 12:
        print("Password must be at least 12 characters for a platform admin.")
        return 2
    db = get_session_factory(get_settings())()
    try:
        user = db.query(UserModel).filter(UserModel.email == email).first()
        if user is not None:
            print("User already exists; refusing to modify an existing account.")
            return 1
        db.add(
            UserModel(
                id=str(uuid.uuid4()),
                organization_id="platform",
                email=email,
                password_hash=hash_password(password),
                full_name=full_name,
                role=PLATFORM_ADMIN,
            )
        )
        db.commit()
        print(f"Platform admin created: {email}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
