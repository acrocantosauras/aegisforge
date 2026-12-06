"""users.token_version for server-side token revocation

Additive: one NOT NULL column with server default 0, so existing rows and existing
tokens (which carry no version claim and are treated as version 0) stay valid.
"""
import sqlalchemy as sa

from alembic import op

revision = "20261205_tokver"
down_revision = "20261121_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("users", "token_version")
