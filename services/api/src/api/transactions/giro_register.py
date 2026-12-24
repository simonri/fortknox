"""The company's giro register for read_giro_counterparty (port of src/lib/transactions/giro-register.ts, banking.api.18;
crm#1204): its own bankgiro and plusgiro (company settings and every cash account) and the supplier cards that carry a giro
number.

A read that fails leaves its part empty, so the rows simply show what the bank sent: a missing reading is never an error.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.transactions.giro_counterparty import GiroRegister, GiroRegisterSource, build_giro_register


async def _rows_or_none_on_file(session: AsyncSession, sql: str, company_id: UUID | str) -> list[dict[str, Any]]:
  try:
    async with session.begin_nested():
      rows = (await session.execute(text(sql), {"c": company_id})).mappings().all()
  except DBAPIError:
    return []
  return [pg_row(r) for r in rows]


async def load_giro_register_source(session: AsyncSession, company_id: UUID | str) -> GiroRegisterSource:
  """The three reads, as build_giro_register takes them; the web page builds its register from the same rows."""
  settings = await _rows_or_none_on_file(session, "SELECT bankgiro, plusgiro FROM company_settings WHERE company_id = :c", company_id)
  cash_accounts = await _rows_or_none_on_file(session, "SELECT bankgiro, plusgiro FROM cash_accounts WHERE company_id = :c", company_id)
  suppliers = await _rows_or_none_on_file(
    session,
    """SELECT id, name, bankgiro, plusgiro FROM suppliers
       WHERE company_id = :c AND (bankgiro IS NOT NULL OR plusgiro IS NOT NULL) ORDER BY id ASC""",
    company_id,
  )
  return {"own": [*settings, *cash_accounts], "suppliers": suppliers}


async def load_giro_register(session: AsyncSession, company_id: UUID | str) -> GiroRegister:
  return build_giro_register(await load_giro_register_source(session, company_id))
