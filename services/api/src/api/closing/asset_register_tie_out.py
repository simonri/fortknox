"""The anläggningsregister against the books, per asset account (src/lib/bokslut/assets/register-ledger-tie-out.ts).

Planenlig avskrivning is proposed from the register, so a register that holds assets the account does not carry (or the other way
round) makes the year's avskrivning and the asset note disagree with the balance sheet."""

from decimal import Decimal
from typing import NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.bolagsskatt import closing_net_debit
from api.money import round_ore
from api.reports import service as reports


class AssetRegisterDifference(NamedTuple):
  account_number: str
  # Cost of the registered assets on the account on the year's last day.
  register_cost: Decimal
  # The account's closing balance in the books, debit positive.
  ledger_balance: Decimal


async def asset_register_differences(session: AsyncSession, company_id: UUID, *, fiscal_period_id: str, period_end: str) -> list[AssetRegisterDifference]:
  """Compared on the year's last day: the cost of every registered asset acquired on or before it and not disposed of by then, against
  the closing balance of its asset account as the balance sheet reads it (ingående balans included). Only accounts the register uses
  are compared, and a difference under one krona is not reported."""
  register_costs = await repository.registered_asset_costs(session, company_id, period_end)
  if not register_costs:
    return []
  trial_balance = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  balances = {row["account_number"]: round_ore(closing_net_debit(row)) for row in trial_balance["rows"]}
  differences = [AssetRegisterDifference(account, cost, balances.get(account, Decimal(0))) for account, cost in sorted(register_costs.items())]
  return [each for each in differences if abs(each.register_cost - each.ledger_balance) >= 1]
