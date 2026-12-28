""" "Att betala" as a field of the v1 invoice response (port of src/lib/invoices/amount-to-pay-fields.ts, crm#1487).

`total` is the exact amount the books carry; the invoice asks the customer for that total after öresavrundning and any ROT/RUT deduction
(get_amount_to_pay, the figure the PDF, the email and every payment QR print). An integration had only `total` and `ore_rounding` to work
that out, and had to guess the company setting when `ore_rounding` was null. These two fields are the document's own figures:

  amount_to_pay        what the invoice asks for (negative on a credit note)
  ore_rounding_amount  the öresavrundning row it prints (0 when none)

An issued invoice carries its own rounding choice (frozen at issue by the invoices_freeze_ore_rounding trigger), so its figures never
follow a later change of the company setting. A draft without a choice is computed with today's company setting: what it would ask for if
it were issued now.

A row is a mapping of invoice columns: total, currency, and ore_rounding, deduction_total and credited_invoice_id when read.
"""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import Row, read_row
from api.invoices.rounding import get_amount_to_pay


def invoice_amount_to_pay_fields(row: Mapping[str, Any], company: Mapping[str, Any] | None) -> dict[str, Any]:
  """The two fields for one row; `company` decides only a row without its own choice."""
  figures = get_amount_to_pay(row, company)
  return {"amount_to_pay": figures.to_pay, "ore_rounding_amount": figures.rounding["rounding_delta"]}


async def company_ore_rounding_for(session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]]) -> Row | None:
  """The company setting the figures of `rows` need: read only when a row has no choice of its own (a draft), else None. A failed read
  raises, so no figure is ever computed on a guessed setting."""
  if all(row.get("ore_rounding") is not None for row in rows):
    return None
  return await read_row(session, "SELECT ore_rounding FROM company_settings WHERE company_id = CAST(:c AS uuid)", c=str(company_id))


async def with_amount_to_pay(session: AsyncSession, company_id: Any, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """`rows` with the two fields added: the one projection every reader outside the app gets them from (the v1 invoice and customer
  responses, the MCP invoice reads), so no surface reports the exact total as what is owed."""
  company = await company_ore_rounding_for(session, company_id, rows)
  return [{**row, **invoice_amount_to_pay_fields(row, company)} for row in rows]
