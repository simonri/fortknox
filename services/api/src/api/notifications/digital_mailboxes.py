"""Digital mailboxes (the channels module's src/lib/digital-mailboxes: Kivra and Billo). Stubs for what the inbound
webhook routes (api.webhooks.endpoints, events.api.03) need before channels is ported (PLAN 4.10). Shapes are the TS's,
as dicts with its field names; channels replaces each body and keeps the signature.
"""

from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.common.port_stub import PortStub


class DigitalMailboxApiError(Exception):
  """http.ts DigitalMailboxApiError: a failed call to Kivra or Billo. `provider_code` is the provider's own error code, when
  it sent one; the message never carries a response body. Owner value (RULINGS 1) for invoicing.api.23."""

  def __init__(
    self,
    provider: Literal["kivra", "billo"],
    kind: Literal["auth", "not_found", "conflict", "rejected", "rate_limited", "unavailable", "network"],
    message: str,
    status: int | None = None,
    provider_code: str | None = None,
  ) -> None:
    super().__init__(message)
    self.provider = provider
    self.kind = kind
    self.status = status
    self.provider_code = provider_code


def get_digital_mailbox_providers() -> dict[str, Any]:
  """providers.ts getDigitalMailboxProviders: the configured providers by id ('kivra', 'billo'), each with `receiver`
  (a MailboxReceiver, or None), `sender` (a MailboxSender, or None, its members in snake_case) and `config`
  (`webhookSecret` among it). A provider without configuration is absent."""
  raise PortStub("src/lib/digital-mailboxes/providers.ts:getDigitalMailboxProviders")


def parse_billo_webhook(event_type: str | None, payload: str) -> dict[str, Any]:
  """billo.ts parseBilloWebhook: `{eventType, documentId, enrollmentId, ...}` of a Billo callback; raises
  DigitalMailboxApiError when the body is not JSON."""
  raise PortStub("src/lib/digital-mailboxes/billo.ts:parseBilloWebhook")


def parse_kivra_webhook(payload: str) -> dict[str, Any] | None:
  """kivra.ts parseKivraWebhook: `{id, type, companyKey, contentKey, vatNumber}` of a Kivra Partner API event, None for
  an event type it does not act on; raises DigitalMailboxApiError when the body is not JSON."""
  raise PortStub("src/lib/digital-mailboxes/kivra.ts:parseKivraWebhook")


def verify_kivra_webhook_signature(*, secret: str, payload: str, timestamp: str | None, signatures: list[str], now_ms: float | None = None) -> bool:
  """kivra.ts verifyKivraWebhookSignature: X-KIVRA-SIGNATURE v1=<hex HMAC-SHA256 of "<t>:<raw body>">, any of the
  values, with a five-minute replay window."""
  raise PortStub("src/lib/digital-mailboxes/kivra.ts:verifyKivraWebhookSignature")


async def find_receiving_connection(session: AsyncSession, provider: str, ref: dict[str, str | None]) -> dict[str, Any] | None:
  """connections.ts findReceivingConnection: the digital_mailbox_connections row of this provider for `accountRef` or
  `mailboxRef`, or None."""
  raise PortStub("src/lib/digital-mailboxes/connections.ts:findReceivingConnection")


async def resolve_inbox_owner(session: AsyncSession, connection: dict[str, Any]) -> str | None:
  """receive.ts resolveInboxOwner: the member who owns what the connection files (who connected it while still a
  member, else the company's owner), or None."""
  raise PortStub("src/lib/digital-mailboxes/receive.ts:resolveInboxOwner")


async def deliver_mailbox_document(
  session: AsyncSession, *, connection: dict[str, Any], receiver: Any, ref: str, owner_id: str, actor: dict[str, str], log: Logger
) -> str:
  """receive.ts deliverMailboxDocument: fetch one document from the provider and file it in the company's inbox, unless
  its arrival is recorded already. Answers the outcome ('filed', 'duplicate', ...)."""
  raise PortStub("src/lib/digital-mailboxes/receive.ts:deliverMailboxDocument")


async def on_kivra_integration_created(session: AsyncSession, event: dict[str, Any], log: Logger) -> str | None:
  """connect.ts onKivraIntegrationCreated: bind the Kivra company key to the company its VAT number names; answers the
  company id, or None."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:onKivraIntegrationCreated")


async def on_kivra_integration_deleted(session: AsyncSession, company_key: str) -> int:
  """connect.ts onKivraIntegrationDeleted: end the receiving connections of this Kivra company key; answers how many."""
  raise PortStub("src/lib/digital-mailboxes/connect.ts:onKivraIntegrationDeleted")


async def get_connection(session: AsyncSession, company_id: Any, provider: str) -> dict[str, Any] | None:
  """connections.ts getConnection: the company's digital_mailbox_connections row for the provider, or None; raises on a
  failed read."""
  raise PortStub("src/lib/digital-mailboxes/connections.ts:getConnection")


def is_active_sender(connection: dict[str, Any] | None) -> bool:
  """sending-not-active.ts isActiveSender: sending switched on (send_state 'active') with a tenant_ref."""
  raise PortStub("src/lib/digital-mailboxes/sending-not-active.ts:isActiveSender")


def sending_not_active_refusal(provider: str, connection: dict[str, Any] | None) -> dict[str, Any]:
  """sending-not-active.ts sendingNotActiveRefusal: `{code, details: {state}, messageSv, messageEn, remediation}`, code
  DIGITAL_MAILBOX_SENDING_NOT_ACTIVE and state 'off', 'pending' or 'rejected'."""
  raise PortStub("src/lib/digital-mailboxes/sending-not-active.ts:sendingNotActiveRefusal")


def personnummer12(value: str | None) -> str | None:
  """identifiers.ts personnummer12: the twelve-digit personnummer, or None when the value is not a valid one."""
  raise PortStub("src/lib/digital-mailboxes/identifiers.ts:personnummer12")


def payslip_employer_contact(employer: dict[str, str | None]) -> dict[str, str] | None:
  """identifiers.ts payslipEmployerContact: the employer's address, email and phone as a payslip carries them, or None
  while any of them is missing or not usable."""
  raise PortStub("src/lib/digital-mailboxes/identifiers.ts:payslipEmployerContact")


def phone_to_e164(raw: str | None) -> str | None:
  """identifiers.ts phoneToE164: a phone number as E.164 (+46...), or None when it is not one."""
  raise PortStub("src/lib/digital-mailboxes/identifiers.ts:phoneToE164")
