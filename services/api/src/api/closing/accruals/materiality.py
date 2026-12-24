"""When a periodisering may be left out, by the rules that apply to the company and the räkenskapsår
(src/lib/bokslut/accruals/materiality.ts).

- K2 (BFNAR 2016:10) 2.4/2.4A: inkomster and utgifter that each fall below the limit need not be accrued. 7 000 kr
  under BFNAR 2025:2, which applies to räkenskapsår beginning after 2025-12-31 and to a förlängt first year beginning
  after 2025-06-30 that ends 2026-12-31 or later (its transition rule 1); 5 000 kr before. BFN's kommentar to 2.4: the
  test is the amount on each faktura or avtal, never the computed periodiseringsbelopp. 2.4B still requires accruing
  when the left-out items together are material, which is why the result is advice only.
- K3 (BFNAR 2012:1): no blanket limit, only the general materiality rule (ÅRL 2:3 a). A K3 company is never told an
  item need not be accrued.
- Årsbokslut forms the product closes under förenklat årsbokslut (K1: enskild firma BFNAR 2006:1, ideell förening
  BFNAR 2010:1): 5 000 kr. BFNAR 2006:1 2.4 is 5 000 kr (its 2025 amendment changed 6.38 and 6.47 only). BFNAR 2017:3
  (fullt årsbokslut) moves to 7 000 kr through BFNAR 2026:1 for räkenskapsår beginning after 2026-12-31, but nothing
  stored says which of the two a company closes under, so the lower limit stays: advice under it holds under either.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.common.shared_types import AccountingFramework, EntityType
from api.companies.entity_type import simplified_year_end_regelverk

type AccrualRegelverk = Literal["K1", "K2", "K3"]

# K2 2.4 before BFNAR 2025:2, and K1 (BFNAR 2006:1, BFNAR 2010:1).
ACCRUAL_LIMIT_SEK = Decimal(5000)
# K2 2.4/2.4A as amended by BFNAR 2025:2.
ACCRUAL_LIMIT_FROM_BFNAR_2025_2_SEK = Decimal(7000)


@dataclass(frozen=True)
class AccrualMateriality:
  regelverk: AccrualRegelverk
  # SEK; None when the rules have no blanket limit (K3).
  limit_sek: Decimal | None


def bfnar_2025_2_applies(period_start: str, period_end: str) -> bool:
  """Whether BFNAR 2025:2 (and with it the 7 000 kr K2 limit) applies to the räkenskapsår."""
  if period_start > "2025-12-31":
    return True
  return period_start > "2025-06-30" and period_end >= "2026-12-31"


def accrual_regelverk(entity_type: EntityType | None, framework: AccountingFramework | None) -> AccrualRegelverk:
  """The regelverk whose accrual relief applies. An årsbokslut form follows its förenklat årsbokslut (by capability,
  not by form name); otherwise the framework decides. An unknown framework is K2, the column's default."""
  if entity_type and simplified_year_end_regelverk(entity_type) == "K1":
    return "K1"
  return "K3" if framework == "k3" else "K2"


def accrual_materiality(entity_type: EntityType | None, framework: AccountingFramework | None, *, period_start: str, period_end: str) -> AccrualMateriality:
  regelverk = accrual_regelverk(entity_type, framework)
  if regelverk == "K3":
    return AccrualMateriality(regelverk, None)
  if regelverk == "K1":
    return AccrualMateriality(regelverk, ACCRUAL_LIMIT_SEK)
  return AccrualMateriality(regelverk, ACCRUAL_LIMIT_FROM_BFNAR_2025_2_SEK if bfnar_2025_2_applies(period_start, period_end) else ACCRUAL_LIMIT_SEK)


async def accounting_framework_for_year(session: AsyncSession, company_id: UUID, fiscal_period_id: Any) -> AccountingFramework | None:
  """The company's accounting framework for the räkenskapsår: the one place the accruals read it. Accounted reads the
  company's value (companies.accounting_framework) here, not yet the year's, so `fiscal_period_id` is unused. None when
  it cannot be read."""
  framework = await repository.company_accounting_framework(session, company_id)
  return cast(AccountingFramework, framework) if framework in ("k2", "k3") else None
