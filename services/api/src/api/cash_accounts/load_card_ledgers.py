"""The ledgers of the company's cards (src/lib/cash-accounts/load-card-ledgers.ts, banking.api.13).

Ported ahead at the owner's target by bookkeeping.delta.21 (stubs/bookkeeping.csv): evaluate_mapping_rules settles a
bank leg that sits on a card's ledger. banking.api.13 brings findCardCashAccount and closes the file.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.cash_accounts.card_ledger import is_card_ledger_account

log = structlog.get_logger("cash-accounts/card-ledgers")


async def load_card_ledgers(session: AsyncSession, company_id: UUID | str) -> list[str]:
  """loadCardLedgers: the ledgers of the company's cards (cash_accounts kind 'card'), the money ledgers settle_bank_leg
  moves a bank leg off besides 19xx. A failed read answers [] and logs: the proposal then books as before this existed,
  and the commit guard still refuses a wrong bank leg."""
  try:
    async with session.begin_nested():
      ledgers = (
        (
          await session.execute(
            text("SELECT ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND kind = 'card'"),
            {"c": str(company_id)},
          )
        )
        .scalars()
        .all()
      )
  except DBAPIError as error:
    log.warning("card ledger lookup failed; settling without them", companyId=str(company_id), error=pg_error_message(error))
    return []
  return [ledger for ledger in ledgers if is_card_ledger_account(ledger)]


def needs_card_ledgers(pair: Mapping[str, Any], transaction_amount: Any, settlement_account: str) -> bool:
  """needsCardLedgers: whether settling this pair on the row's ledger needs the company's card ledgers: its bank leg is
  card-shaped and not already the row's own ledger."""
  bank_leg = pair["credit_account"] if transaction_amount < 0 else pair["debit_account"]
  return is_card_ledger_account(bank_leg) and bank_leg != settlement_account
