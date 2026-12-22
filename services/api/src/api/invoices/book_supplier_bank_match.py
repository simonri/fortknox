"""Book one bank payment as the payment of one supplier invoice (port of src/lib/invoices/book-supplier-bank-match.ts, in
part: supplierBankMatchFx, ported early by banking.delta.02 for the match preview; bookSupplierBankMatch itself is
invoicing.api.22's)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import ledger_carried_sek
from api.currency import riksbanken
from api.money import to_double


async def supplier_bank_match_fx(
  session: AsyncSession,
  company_id: UUID | str,
  invoice: Mapping[str, Any],
  transaction: Mapping[str, Any],
  *,
  pending_payable_sek: Any = None,
  dry_run: bool = False,
) -> dict[str, Any]:
  """supplierBankMatchFx: what plan_supplier_bank_match needs of the world, read one way for the POST and its preview, as
  {paymentRate, carriedSek}: the payment-day rate of a row in another currency than the invoice, and what 244x carries for
  a foreign invoice. A registration this match books first has no voucher yet, so its dry run's skuld
  (`pending_payable_sek`) stands in. `dry_run` keeps a preview off the shared rate cache."""
  payment_rate: Any = None
  if transaction["currency"] != invoice["currency"]:
    rate = await riksbanken.fetch_exchange_rate(invoice["currency"], transaction["date"], None if dry_run else session)
    payment_rate = rate["rate"] if rate and to_double(rate["rate"]) > 0 else None
  carried = pending_payable_sek
  if carried is None:
    carried = await ledger_carried_sek.carried_sek_of(session, company_id, "supplier", invoice)
  return {"paymentRate": payment_rate, "carriedSek": carried}
