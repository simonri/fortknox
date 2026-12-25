"""A supplier invoice registered without the editor (an agent's staged invoice from the inbox, an API client's registration)
whose payment reference is already on another invoice of the supplier (crm#2253). Port of
src/lib/supplier-invoices/reference-reuse-notice.ts.

The editor asks a person in the two cases duplicate_lookup names (needs_acknowledgement): the reference is on one other live
invoice of the supplier, or on one with the same date and amount. Here the same two cases get the same sentence, in Swedish
for the proposal's warning line and in English for the agent, and the invoice it names as data. On two or more invoices with
other dates or amounts the reference is how the supplier invoices, and nothing is said, as in the editor. Advice only:
nothing refuses a reused reference, and a company rule that would book the staged invoice without a person holds it instead.
"""

from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.logging import Logger
from api.supplier_invoices import duplicate_lookup
from api.supplier_invoices.display_figures import supplier_invoice_display_figures
from api.supplier_invoices.duplicate_lookup import RegisteredSupplierInvoice
from api.supplier_invoices.duplicate_sentences import reused_reference_text


class PaymentReferenceReused(TypedDict):
  """The invoice that already carries the reference, as a proposal and an API answer name it."""

  invoice: RegisteredSupplierInvoice  # the same document again when there is one, else the newest that carries the reference
  count: int  # how many other live invoices of the supplier carry it
  twin: bool  # the invoice has the same date and amount: the same document again


class ReferenceReuseNotice(TypedDict):
  reused: PaymentReferenceReused
  message_sv: str
  message_en: str


async def reference_reuse_notice(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  supplier_id: UUID | str,
  reference: str | None,
  total: Any,
  log: Logger,
  number: str | None = None,
  invoice_date: str | None = None,
  currency: str | None = None,
  exclude_invoice_id: UUID | str | None = None,
  ore_rounding: bool | None = None,
  paid_privately: bool = False,
) -> ReferenceReuseNotice | None:
  """What the registration is told about its payment reference, or None: no reference, a person's utlägg (paid already, so
  the editor asks nothing), none of the supplier's other live invoices carries it, or it is routine for the supplier.
  `total` is the total incl. VAT as registered; the lookup is asked, as the editor asks it, with the amount to pay
  (öresavrundning applied). `exclude_invoice_id` leaves out the invoice just registered, when the question is asked after
  it. A lookup that fails says nothing, logged."""
  if not reference or paid_privately:
    return None
  try:
    figures = supplier_invoice_display_figures({"total": total, "currency": currency if currency is not None else "SEK", "ore_rounding": ore_rounding})
    found = await duplicate_lookup.lookup_supplier_invoice_duplicates(
      session,
      company_id,
      supplier_id=supplier_id,
      number=number,
      reference=reference,
      invoice_date=invoice_date,
      total=figures["toPay"],
      currency=currency,
      exclude_invoice_id=exclude_invoice_id,
    )
    reuse = found["reference"]
    if reuse is None or not reuse["needs_acknowledgement"]:
      return None
    return {
      "reused": {"invoice": reuse["twin"] or reuse["invoice"], "count": reuse["count"], "twin": reuse["twin"] is not None},
      "message_sv": reused_reference_text("sv", reuse),
      "message_en": reused_reference_text("en", reuse),
    }
  except Exception as err:
    log.warning("payment reference lookup failed (nothing said about a reused reference)", error=str(err))
    return None
