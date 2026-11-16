"""The journal entry of a lagstadgad påminnelseavgift (statutory reminder fee, default 60 kr per Lag 1981:739); port of
lib/bookkeeping/reminder-fee-entries.ts.

  Debit  1510 Kundfordringar                         (the customer now owes the fee)
  Credit 3990 Övriga ersättningar, bidrag och intäkter

Reminder fees are administrative compensation, not interest income (8313), so they sit in 39xx. Dröjsmålsränta is
not booked on reminder send: it is recognised when the customer pays it. Source type 'reminder_fee'. Both legs carry
the reminded invoice's default_dimensions, as the invoice payment does. The input keeps the TS's camelCase keys; the
engine is called through its module.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.dimensions import service as dimensions
from api.money import js_round2

log = structlog.get_logger("bookkeeping.reminder-fee")


async def create_reminder_fee_entry(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, str] | None:
  """Book the påminnelseavgift; `{"journal_entry_id": id}`, or None when the fee is not positive or no open fiscal
  period covers `asOfDate` (nothing booked: the caller must not charge the fee). Raises on hard failures.

  input_: invoiceId, invoiceNumber, companyId, userId, feeAmount (SEK), asOfDate, invoiceDefaultDimensions?
  """
  invoice_id = input_["invoiceId"]
  invoice_number = input_["invoiceNumber"]
  company_id: UUID | str = input_["companyId"]
  user_id: UUID | str = input_["userId"]
  fee_amount = input_["feeAmount"]
  as_of_date = input_["asOfDate"]

  if fee_amount <= 0:
    log.info("skipping reminder fee booking: feeAmount is zero", invoiceId=invoice_id, companyId=str(company_id))
    return None

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, as_of_date)
  if not fiscal_period_id:
    log.warning("no open fiscal period for reminder fee", invoiceId=invoice_id, companyId=str(company_id), asOfDate=as_of_date)
    return None

  rounded = js_round2(fee_amount)
  description = f"Påminnelseavgift faktura {invoice_number}"

  entry_input: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": as_of_date,
    "description": description,
    "source_type": "reminder_fee",
    "source_id": invoice_id,
    "lines": [
      {"account_number": "1510", "debit_amount": rounded, "credit_amount": 0, "line_description": description},
      {"account_number": "3990", "debit_amount": 0, "credit_amount": rounded, "line_description": description},
    ],
  }

  bag = dimensions.coerce_dimensions_bag(input_.get("invoiceDefaultDimensions"))
  if bag:
    # A copy per line: a shared bag would let one line's mutation leak into the other.
    for line in entry_input["lines"]:
      line["dimensions"] = dict(bag)

  entry = await engine.create_journal_entry(session, company_id, user_id, entry_input)
  return {"journal_entry_id": entry["id"]}
