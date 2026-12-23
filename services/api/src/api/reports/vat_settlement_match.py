"""Which momsperiod a momsredovisning settles, read by amount (src/lib/reports/vat-settlement-match.ts, reports.api.15).

Stub (PLAN 4.10): reports owns the port. The unexplained VAT check (reconciliation.api.06) needed the pure half, ported
ahead whole; the reads raise until reports.api.15.
"""

from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.common.port_stub import PortStub

# Ruta 49 is filed in whole kronor (öretal faller bort): the net may differ from the öre sum by under a krona.
FILED_ROUNDING = 1

# Days after a period's end a momsredovisning dated late is looked for: the latest statutory due date (SFL 26 kap.
# 33-33b §§) plus the time Skatteverket's debit and the verifikat that follows it take. What ties a verifikat to the
# period is its amount; the window only bounds the search.
LATE_LOOKAHEAD_DAYS = 400


class PeriodVatBalance(TypedDict):
  """A period's VAT as its momsredovisning clears it."""

  # The balances on the accounts the momsredovisning clears, as their net (credit minus debit), at exact öre.
  cleared: Decimal
  # Ruta 49 as filed, whole kronor (positive = att betala).
  filed_net: Decimal


class SettlementVerifikat(TypedDict):
  """A posted momsredovisning verifikat, summed the way a period's balances are."""

  journal_entry_id: str
  entry_date: str
  status: str
  source_type: str | None
  voucher_series: str | None
  voucher_number: int | None
  # Voucher and text, "A13 Moms 2024".
  label: str
  # Debit minus credit over its 26xx lines but 2650: the VAT balances it clears.
  cleared: Decimal
  # What it moves to 2650/1650, or else to the skattekonto: credit minus debit (positive = att betala).
  net: Decimal
  via: Literal["net_account", "tax_account"]


def near_filed(a: Decimal, b: Decimal) -> bool:
  return abs(a - b) < FILED_ROUNDING


def settles_period(settlement: SettlementVerifikat, period: PeriodVatBalance) -> bool:
  """settlesPeriod: the verifikat clears exactly the period's VAT balances and moves the net as filed (or at öre). A
  period with no net to file has nothing a verifikat could be tied to by amount."""
  if abs(period["filed_net"]) < FILED_ROUNDING:
    return False
  return near_filed(settlement["cleared"], period["cleared"]) and (
    near_filed(settlement["net"], period["filed_net"]) or near_filed(settlement["net"], period["cleared"])
  )


def late_settlement_lookup_end(period_end: str, proposed_entry_date: str) -> str:
  """lateSettlementLookupEnd: the last day a momsredovisning dated after the period is looked for; never before the date
  the proposal itself would book on."""
  return max(proposed_entry_date, add_days_iso(period_end, LATE_LOOKAHEAD_DAYS))


async def settlements_dated(session: AsyncSession, company_id: UUID | str, from_: str, to: str) -> list[SettlementVerifikat]:
  """settlementsDated: the posted momsredovisningar dated from `from_` through `to`, oldest first: tagged vat_settlement,
  or by either settlement shape of get_vat_declaration_totals; never a storno of one."""
  raise PortStub("src/lib/reports/vat-settlement-match.ts:settlementsDated")
