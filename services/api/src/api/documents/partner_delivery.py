"""The partner door into the Inkorg: POST /api/v1/companies/{id}/inbox-items (port of src/lib/intake/partner-delivery.ts).

A partner (a digital mailbox such as Billo) delivers a supplier invoice or a receipt the way a person uploads one:
through the invoice-inbox extension's shared pipeline (content dedupe, extraction, Arkiv), among the Inkorg's open items
for a person or a granted agent to book. Nothing is booked on arrival.

Core never imports the extension, so the v1 route reaches the pipeline through the integrations registry. This module
holds the shared shapes, so the extension and the route agree on the contract without core importing the extension,
plus the business-key lookup the route runs before filing anything.
"""

from typing import Any, Final, Literal, NotRequired, Protocol, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import error_message, js_slice
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.documents import repository

log = create_logger("intake/partner-delivery")

# The extension that owns the pipeline, and the service it registers.
INVOICE_INBOX_EXTENSION_ID: Final = "invoice-inbox"

# The canonical door id of a partner delivery (ARRIVAL_SOURCES).
PARTNER_DELIVERY_SOURCE: Final = "partner_api"

# What a delivery may declare it is: the same two kinds as the +lev / +ver address tags.
INBOX_DELIVERY_KINDS: Final = ("supplier_invoice", "receipt")
type InboxDeliveryKind = Literal["supplier_invoice", "receipt"]


class InboxDeliveryFile(TypedDict):
  name: str
  buffer: bytes
  type: str


class InboxDeliveryInput(TypedDict):
  user_id: str
  company_id: str
  file: InboxDeliveryFile
  kind_hint: NotRequired[InboxDeliveryKind | None]
  # Shown as the item's sender (email_from), the way a Peppol item shows its supplier.
  sender_name: NotRequired[str | None]
  subject: NotRequired[str | None]
  # ISO timestamp the partner received it; the item shows it as its arrival time.
  received_at: NotRequired[str | None]
  channel_context: dict[str, Any]


class InboxDeliveryResult(TypedDict):
  document_id: str
  inbox_item_id: str
  # True when the same content was already in the Inkorg and that item was returned.
  deduplicated: bool


class FileInboxDelivery(Protocol):
  async def __call__(self, session: AsyncSession, input: InboxDeliveryInput) -> InboxDeliveryResult: ...  # noqa: A002 - the TS parameter name


class InvoiceInboxServices(TypedDict):
  """The invoice-inbox extension's registry services, as the v1 route reads them."""

  file_inbox_delivery: FileInboxDelivery


def partner_channel_context(*, key_label: str | None, external_ref: str | None) -> dict[str, Any]:
  """partnerChannelContext: the channel_context a partner delivery is filed with."""
  label = js_trim(key_label) if key_label else ""
  return {
    "channel": PARTNER_DELIVERY_SOURCE,
    "intake_source": PARTNER_DELIVERY_SOURCE,
    "partner_key_label": js_slice(label, 200) if label else None,
    "external_ref": external_ref,
  }


class PartnerDeliveryHit(TypedDict):
  """A delivery already recorded under the partner's external_ref."""

  arrival_id: str
  document_id: str | None
  inbox_item_id: str | None
  # SHA-256 of what that delivery archived, when known.
  original_sha256: str | None


async def find_partner_delivery(session: AsyncSession, company_id: Any, external_ref: str) -> PartnerDeliveryHit | None:
  """findPartnerDelivery: the delivery recorded under (company, 'partner_api', external_ref), with what it produced.
  The arrival is the business key: arrivals are unique on (company_id, source, source_ref), so a repeated external_ref
  resolves to the first delivery.

  Best effort like the arrivals themselves: a failed read logs and answers None, so the delivery proceeds and the
  pipeline's content dedupe still returns the existing item for the same file."""
  try:
    found = await repository.fetch(
      session,
      "SELECT id::text AS id, original_sha256 FROM arrivals WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND source = :s AND source_ref = :r",
      {"c": str(company_id), "s": PARTNER_DELIVERY_SOURCE, "r": external_ref},
    )
    if found.error is not None:
      raise RuntimeError(found.error.get("message"))
    arrival = found.first
    if not arrival:
      return None

    produced = await repository.fetch(
      session,
      """
      SELECT output_kind, output_id::text AS output_id, position FROM arrival_outputs
      WHERE company_id = CAST(CAST(:c AS text) AS uuid) AND arrival_id = CAST(:a AS uuid)
      ORDER BY position ASC
      """,
      {"c": str(company_id), "a": arrival["id"]},
    )
    if produced.error is not None:
      raise RuntimeError(produced.error.get("message"))
    rows = produced.rows
    return {
      "arrival_id": arrival["id"],
      "document_id": next((o["output_id"] for o in rows if o["output_kind"] == "document"), None),
      "inbox_item_id": next((o["output_id"] for o in rows if o["output_kind"] == "inbox_item"), None),
      "original_sha256": arrival["original_sha256"],
    }
  except Exception as err:
    log.warn("partner delivery lookup failed; filing through content dedupe", {"companyId": str(company_id), "reason": error_message(err)})
    return None
