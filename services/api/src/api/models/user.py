from datetime import datetime
from uuid import UUID

from sqlalchemy import TIMESTAMP, Boolean, SmallInteger, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from api.common.utils import generate_uuid
from api.models.base import Model


class User(Model):
  """An account (replaces Supabase's auth.users). Erased accounts stay as tombstones for the foreign keys."""

  __tablename__ = "users"
  __table_args__ = {
    "comment": (
      "Fortknox accounts, keyed by our own id (replaces auth.users). Erased accounts stay as tombstones: email cleared, the row kept for the foreign keys."
    )
  }

  id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=generate_uuid, server_default=text("gen_random_uuid()"))
  auth0_sub: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
  email: Mapped[str | None] = mapped_column(Text, nullable=True)
  email_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
  has_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
  # IANA name reported by the user's own apps; lets agents work in local days.
  timezone: Mapped[str | None] = mapped_column(Text, nullable=True)
  created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, server_default=text("now()"))
  deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
  # A login-address change awaiting confirmation (GoTrue's auth.users columns, migration 0004): the new address, the
  # SHA-256 digests of the two confirmation tokens (current mailbox, new mailbox), when they were sent, and how many
  # of the two have been confirmed (0 or 1; the second applies the change and clears the columns).
  email_change: Mapped[str | None] = mapped_column(Text, nullable=True)
  email_change_token_current: Mapped[str | None] = mapped_column(Text, nullable=True)
  email_change_token_new: Mapped[str | None] = mapped_column(Text, nullable=True)
  email_change_sent_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
  email_change_confirm_status: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
