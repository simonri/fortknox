"""Digital mailboxes (the channels module's src/lib/digital-mailboxes: Kivra and Billo). Stubs for what the inbound
webhook routes (api.webhooks.endpoints, events.api.03) need before channels is ported (PLAN 4.10). Shapes are the TS's,
as dicts with its field names; channels replaces each body and keeps the signature.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import Logger
from api.common.port_stub import PortStub


def get_digital_mailbox_providers() -> dict[str, Any]:
  """providers.ts getDigitalMailboxProviders: the configured providers by id ('kivra', 'billo'), each with `receiver`
  (a MailboxReceiver, or None) and `config` (`webhookSecret` among it). A provider without configuration is absent."""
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
