"""Record broadcast delivery and reserve ambiguous lead creation attempts."""

import sqlalchemy as sa
from alembic import op

revision = "2026_12_08_delivery_history"
down_revision = "2026_02_19_add_current_manager"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bitrix_lead_attempt",
        sa.Column("tg_id", sa.BigInteger(), primary_key=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "broadcast_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("admin_id", sa.BigInteger(), nullable=False),
        sa.Column("source_chat_id", sa.BigInteger(), nullable=False),
        sa.Column("source_message_id", sa.BigInteger(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("source_chat_id", "source_message_id", name="uq_broadcast_run_source"),
    )
    op.create_index("ix_broadcast_run_admin_id", "broadcast_run", ["admin_id"])
    op.create_table(
        "broadcast_delivery",
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("broadcast_run.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tg_id", sa.BigInteger(), primary_key=True),
        sa.Column("deal_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
        sa.Column("crm_status", sa.String(16), nullable=True),
        sa.Column("failure", sa.String(100), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("broadcast_delivery")
    op.drop_table("broadcast_run")
    op.drop_table("bitrix_lead_attempt")
