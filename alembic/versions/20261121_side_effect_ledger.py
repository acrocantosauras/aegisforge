"""side-effect ledger for idempotent, duplicate-safe tool execution

Additive only (one new table); no existing data is modified.
"""
import sqlalchemy as sa

from alembic import op

revision = "20261121_ledger"
down_revision = "20261117_onboarding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "side_effect_ledger",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("idempotency_key", sa.String(64), nullable=False),
        sa.Column("organization_id", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("workflow_id", sa.String(64), nullable=True),
        sa.Column("task_id", sa.String(64), nullable=True),
        sa.Column("tool_name", sa.String(128), nullable=False),
        sa.Column("args_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("result", sa.Text, nullable=True),
        sa.Column("error", sa.String(512), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_side_effect_ledger_idempotency_key", "side_effect_ledger", ["idempotency_key"], unique=True)
    op.create_index("ix_side_effect_ledger_organization_id", "side_effect_ledger", ["organization_id"])
    op.create_index("ix_side_effect_ledger_request_id", "side_effect_ledger", ["request_id"])
    op.create_index("ix_side_effect_ledger_workflow_id", "side_effect_ledger", ["workflow_id"])


def downgrade() -> None:
    op.drop_table("side_effect_ledger")
