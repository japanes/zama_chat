"""The chat that controls lead_gen (app/leadgen): one dialog per person, its messages.

A person is an admin of lead_gen (`admin:<login>`) or a Telegram profile (`tg:<id>`).
"""

import uuid
from typing import Any

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, CreatedMixin, IdMixin, TimestampsMixin


class LeadgenDialog(IdMixin, TimestampsMixin, Base):
    __tablename__ = "leadgen_dialogs"

    # "admin:<login>" / "tg:<telegram id>"
    actor_key: Mapped[str] = mapped_column(String(200), unique=True)
    via: Mapped[str] = mapped_column(String(16))
    # as lead_gen wants it: {"via": "admin", "user": …} / {"via": "telegram", "telegram_id": …}
    actor: Mapped[dict[str, Any]] = mapped_column(default=dict)
    # what the bot waits for: {"pending": {"kind": "apply" | "undo", …, "message_id"}}
    state: Mapped[dict[str, Any]] = mapped_column(default=dict)


class LeadgenMessage(IdMixin, CreatedMixin, Base):
    __tablename__ = "leadgen_messages"
    __table_args__ = (Index("ix_leadgen_messages_dialog_id", "dialog_id", "id"),)

    dialog_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("leadgen_dialogs.id", ondelete="CASCADE")
    )
    role: Mapped[str] = mapped_column(String(8))  # user | bot
    text: Mapped[str] = mapped_column(Text)
    # bot: {"kind", "buttons": [{action, label}], "links": [{label, url}], "results"…}
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
