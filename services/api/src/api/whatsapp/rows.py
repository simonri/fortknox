"""The WhatsApp rows as the channel's services read them: snapshots, so a write goes through a guarded statement."""

from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any, Self
from uuid import UUID

type ConversationContext = dict[str, Any]
"""whatsapp_conversations.context; its keys are listed in api.whatsapp.conversation."""


def iso_ms(at: datetime) -> str:
  """Date.prototype.toISOString()."""
  return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Row:
  @classmethod
  def of(cls, row: dict[str, Any]) -> Self:
    return cls(**{f.name: row[f.name] for f in fields(cls)})


@dataclass(frozen=True, slots=True)
class PhoneLink(_Row):
  id: UUID
  user_id: UUID
  phone_hash: str
  phone_enc: str
  phone_masked: str
  default_company_id: UUID | None
  last_company_id: UUID | None
  revoked_at: datetime | None
  muted_at: datetime | None


@dataclass(frozen=True, slots=True)
class Conversation(_Row):
  id: UUID
  phone_link_id: UUID
  state: str
  context: ConversationContext
  company_id: UUID | None
  service_window_expires_at: datetime | None
  debounce_until: datetime | None
  pending_ack: bool
  last_inbound_at: datetime | None
  last_outbound_at: datetime | None
  updated_at: datetime
