"""Connecting a company to Kivra and Billo (src/lib/digital-mailboxes/connect.ts): stubs until their part of channels.api.05 lands.

A ConnectOutcome is `{"ok": True, "data": ...}` or `{"ok": False, "code": <DIGITAL_MAILBOX_*>, "reason"?: str}`; a connection is a
digital_mailbox_connections row (connections.py)."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.common.port_stub import PortStub
from api.notifications.digital_mailboxes.types import DigitalMailboxProviderId

type ConnectOutcome = dict[str, Any]


async def load_company_identity(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """loadCompanyIdentity: `{companyId, name, orgNumber, addressLine1, postalCode, city, isSandbox}` from company_settings."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:loadCompanyIdentity")


async def connect_kivra_receive(session: AsyncSession, *, company_id: UUID, user_id: UUID, log: Logger) -> ConnectOutcome:
  """connectKivraReceive: data is `{connection, onboardingUrl}`, the URL None once the activation is seen."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:connectKivraReceive")


async def activate_pending_kivra(session: AsyncSession, kivra: Any, connection: dict[str, Any], org_number: str, log: Logger) -> ConnectOutcome:
  """activatePendingKivra: data is the activated connection, or None while Kivra does not list the company."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:activatePendingKivra")


async def on_kivra_integration_created(session: AsyncSession, event: dict[str, Any], log: Logger) -> str | None:
  """onKivraIntegrationCreated: bind the Kivra company key to the company its VAT number names; answers the company id, or None."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:onKivraIntegrationCreated")


async def on_kivra_integration_deleted(session: AsyncSession, company_key: str) -> int:
  """onKivraIntegrationDeleted: end the receiving connections of this Kivra company key; answers how many."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:onKivraIntegrationDeleted")


async def billo_representative_preview(session: AsyncSession, user_id: UUID) -> dict[str, Any]:
  """billoRepresentativePreview: `{name, hasBankIdPersonnummer}`, never the number."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:billoRepresentativePreview")


async def connect_billo_receive(session: AsyncSession, *, company_id: UUID, user_id: UUID, representative: dict[str, str], log: Logger) -> ConnectOutcome:
  """connectBilloReceive: create the company's Billo mailbox with `representative` (`{email, phone}`, the phone in E.164) and start
  reading it; data is the connection."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:connectBilloReceive")


async def disconnect_receive(session: AsyncSession, *, company_id: UUID, provider: DigitalMailboxProviderId, log: Logger) -> dict[str, Any] | None:
  """disconnectReceive: the connection after it, None when there is none; raises when the provider refuses."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:disconnectReceive")


async def activate_sending(session: AsyncSession, *, company_id: UUID, user_id: UUID, provider: DigitalMailboxProviderId, log: Logger) -> ConnectOutcome:
  """activateSending: register the company as a sender at the provider; data is the connection."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:activateSending")


async def check_pending_sender_requests(session: AsyncSession, *, log: Logger, budget_ms: float = 60_000) -> dict[str, Any]:
  """checkPendingSenderRequests: `{checked, activated, rejected, deferred, errors: [{companyId, provider, reason}]}`."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:checkPendingSenderRequests")


async def deactivate_sending(session: AsyncSession, *, company_id: UUID, provider: DigitalMailboxProviderId) -> dict[str, Any] | None:
  """deactivateSending: the connection after it, None when there is none."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:deactivateSending")
