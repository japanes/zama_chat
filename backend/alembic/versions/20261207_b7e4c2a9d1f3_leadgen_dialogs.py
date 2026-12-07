"""leadgen dialogs

The chat that controls lead_gen (app/leadgen): `leadgen_dialogs` — one per person (an admin
of lead_gen or a Telegram profile) with what the bot waits for; `leadgen_messages` — the
dialog's messages, the bot's with buttons, links and the results «Скасувати» takes back.

Revision ID: b7e4c2a9d1f3
Revises: a3d9b6e1c2f4
Create Date: 2026-12-07 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "b7e4c2a9d1f3"
down_revision: str | Sequence[str] | None = "a3d9b6e1c2f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "leadgen_dialogs",
        sa.Column("actor_key", sa.String(length=200), nullable=False),
        sa.Column("via", sa.String(length=16), nullable=False),
        sa.Column("actor", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("state", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leadgen_dialogs")),
        sa.UniqueConstraint("actor_key", name=op.f("uq_leadgen_dialogs_actor_key")),
    )
    op.create_table(
        "leadgen_messages",
        sa.Column("dialog_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=8), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["dialog_id"],
            ["leadgen_dialogs.id"],
            name=op.f("fk_leadgen_messages_dialog_id_leadgen_dialogs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leadgen_messages")),
    )
    op.create_index("ix_leadgen_messages_dialog_id", "leadgen_messages", ["dialog_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_leadgen_messages_dialog_id", table_name="leadgen_messages")
    op.drop_table("leadgen_messages")
    op.drop_table("leadgen_dialogs")
