"""One purchase is booked once: an inbox item whose other half (the invoice or the receipt it came with,
api.documents.inkorg_pairs) is booked already is never booked again as a purchase of its own. Port of
src/lib/operations/inbox-pair-guard.ts, ported early by agent.api.08.

Every door that turns an inbox item into a verifikat, an utlägg or a supplier invoice asks here before anything is
written, and refuses with INBOX_ITEM_PAIR_ALREADY_BOOKED, naming the verifikat, so the half is added to that booking
instead (POST /inkorg/items/{id}/companion).

Refused too: a receipt whose invoice is registered as a supplier invoice, paid or not. The registration (or its payment)
books that purchase, and the receipt follows onto the payment's verifikat.

The same pairing rule as the list (api.agent.inbox_pairings), read for one item. A pairing that cannot be read refuses
nothing: the guard is logged and the door goes on, as the list then shows the items alone.
"""

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.agent.inbox_pairings import read_inbox_pairings
from api.documents.inkorg_pairs_read import read_pairable_item

log = structlog.get_logger(__name__)

PAIR_ALREADY_BOOKED_CODE = "INBOX_ITEM_PAIR_ALREADY_BOOKED"


class PairAlreadyBooked(TypedDict):
  """The other half that already books this purchase."""

  sibling_item_id: str
  """The booked half's inbox item."""
  sibling_kind: Literal["invoice", "receipt"]
  journal_entry_id: str | None
  """The verifikat it is on, when known; None for a supplier invoice registered without one."""
  voucher: str | None
  """Its voucher label (A66), when read."""
  supplier_invoice_id: str | None
  """The supplier invoice the invoice half was registered as, when it was."""


def pair_already_booked_messages(found: Mapping[str, Any]) -> tuple[str, str]:
  """The sentence naming the booking, in Swedish and English."""
  if found["supplier_invoice_id"] and not found["voucher"]:
    return (
      "Fakturan från samma köp är registrerad som leverantörsfaktura, så köpet är redan bokfört. "
      + "Kvittot läggs på betalningens verifikat när betalningen bokförs.",
      "The invoice from the same purchase is registered as a supplier invoice, so the purchase is booked already. "
      + "The receipt goes onto the payment's voucher once the payment is booked.",
    )
  where_sv = f"på verifikat {found['voucher']}" if found["voucher"] else "på ett verifikat"
  where_en = f"on voucher {found['voucher']}" if found["voucher"] else "on a voucher"
  booked_sv = "Fakturan från samma köp är redan bokförd" if found["sibling_kind"] == "invoice" else "Kvittot från samma köp är redan bokfört"
  return (
    f"{booked_sv} {where_sv}. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger.",
    f"The {found['sibling_kind']} from the same purchase is booked already {where_en}. Add this document there instead, so the purchase is not booked twice.",
  )


async def pair_sibling_already_booked(session: AsyncSession, company_id: Any, inbox_item_id: Any) -> PairAlreadyBooked | None:
  """The other half that already books this item's purchase, or None when there is none (or the pairing could not be
  read). Read only."""
  try:
    async with session.begin_nested():
      item = await read_pairable_item(session, company_id, str(inbox_item_id))
      if item is None:
        return None
      pairing = (await read_inbox_pairings(session, company_id, [item], read_deliveries=True)).get(str(item["id"]))
      if pairing is not None and pairing["role"] == "booked_companion":
        return {
          "sibling_item_id": str(pairing["booked_item_id"]),
          "sibling_kind": pairing["booked_kind"],
          "journal_entry_id": pairing.get("journal_entry_id"),
          "voucher": pairing.get("voucher"),
          "supplier_invoice_id": None,
        }
      if pairing is not None and pairing["role"] == "receipt":
        # Its invoice still in the inbox is no booking; one registered as a supplier invoice is.
        invoice = await read_pairable_item(session, company_id, str(pairing["invoice_item_id"]))
        if invoice is not None and invoice.get("created_supplier_invoice_id"):
          return {
            "sibling_item_id": str(invoice["id"]),
            "sibling_kind": "invoice",
            "journal_entry_id": None,
            "voucher": None,
            "supplier_invoice_id": str(invoice["created_supplier_invoice_id"]),
          }
      return None
  except Exception as error:
    log.warning("inbox pair guard could not read the pairing; nothing refused", companyId=str(company_id), inboxItemId=str(inbox_item_id), error=str(error))
    return None


async def refuse_when_pair_booked(session: AsyncSession, company_id: Any, inbox_item_id: Any) -> dict[str, Any] | None:
  """The guard as an operation failure ({ok: False, code, details, message_sv, message_en}), or None when the item may be
  booked."""
  found = await pair_sibling_already_booked(session, company_id, inbox_item_id)
  if found is None:
    return None
  message_sv, message_en = pair_already_booked_messages(found)
  return {
    "ok": False,
    "code": PAIR_ALREADY_BOOKED_CODE,
    "details": {"inbox_item_id": str(inbox_item_id), **found},
    "message_sv": message_sv,
    "message_en": message_en,
  }
