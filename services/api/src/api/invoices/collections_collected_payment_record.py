"""Port of src/lib/collections/collected-payment-record.ts (early, for invoicing.api.16): how a case snapshot records what the
provider collected (collection_collected_payments). Kept apart from the booking (collected-payments.ts) so the case code that
reads snapshots does not load the bookkeeping.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_error import js_slice
from api.invoices.collections_rows import insert_once
from api.models.platform import CollectionCollectedPayment
from api.money import round_ore


async def record_collected_payments(session: AsyncSession, case_row: Mapping[str, Any], snapshot: Mapping[str, Any]) -> int:
  """Store the payments the provider says it collected on a case (its own list), once each. Payments without capital (fees and
  interest the provider keeps) are not stored: nothing of them reaches the company's books. A payment already stored is left as
  it is."""
  stored = 0
  for p in snapshot["collectedPayments"]:
    if not p["paymentRef"] or round_ore(p["capitalPaid"]) <= 0:
      continue
    stored += await insert_once(
      session,
      CollectionCollectedPayment,
      {
        "company_id": case_row["company_id"],
        "case_id": case_row["id"],
        "invoice_id": case_row["invoice_id"],
        "provider_payment_ref": js_slice(p["paymentRef"], 128),
        "paid_at": p["paidAt"],
        "total": round_ore(p["total"]),
        "capital_paid": round_ore(p["capitalPaid"]),
        "to_creditor_other": round_ore(p["toCreditorOther"]),
        "to_agency": round_ore(p["toAgency"]),
      },
      ["case_id", "provider_payment_ref"],
    )
  return stored
