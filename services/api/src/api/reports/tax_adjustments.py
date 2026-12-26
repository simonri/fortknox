"""Tax adjustments the books themselves give (src/lib/reports/tax-adjustments.ts): the BAS accounts the chart names as not
deductible or not taxable, and the figures saved for the year in fiscal_period_tax_adjustments.

Stub (PLAN 4.10) for closing.api.08's year-end block (api.closing.tax_adjustments), which adds the underskottsregister and the
save: reports.api.14 ports the file. MEMBERSHIP_FEE_ACCOUNT is a value stub (RULINGS ruling 1)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.companies.entity_type import EntityType

type TaxAdjustmentType = Literal["non_deductible_expense", "non_taxable_income", "deficit_carryforward"]

MEMBERSHIP_FEE_ACCOUNT = "3901"


@dataclass(frozen=True, slots=True)
class DetectedTaxAdjustmentAccount:
  """An account whose balance is proposed as an adjustment. `ink2s_field` is the INK2S row when it is not the type's catch-all:
  7652 (4.3b) or 7753 (4.5b). `included_by_default` False: shown unticked until the user confirms it applies."""

  account_number: str
  source_key: str
  adjustment_type: TaxAdjustmentType
  description: str
  ink2s_field: Literal["7652", "7753"] | None = None
  included_by_default: bool = True


class TaxAdjustmentItems(NamedTuple):
  items: list[dict[str, Any]]
  deficit_overridden: bool


def detected_tax_adjustment_accounts(entity_type: EntityType | None) -> Sequence[DetectedTaxAdjustmentAccount]:
  """detectedTaxAdjustmentAccounts: the detected-account rules for a legal form; the base list applies to every form."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:detectedTaxAdjustmentAccounts")


async def resolve_form_for_adjustments(session: AsyncSession, company_id: UUID, entity_type: EntityType | None = None) -> EntityType | None:
  """resolveFormForAdjustments: the form given, else the company's. A failed lookup raises: the form-neutral rules would drop 3901
  for an ekonomisk förening."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:resolveFormForAdjustments")


async def load_tax_adjustment_trial_balance(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """loadTaxAdjustmentTrialBalance: every voucher of the year but the resultatavslut ('exclude-final')."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:loadTaxAdjustmentTrialBalance")


async def load_persisted_tax_adjustments(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> list[dict[str, Any]]:
  """loadPersistedTaxAdjustments: the year's saved choices and manual figures ({source_key, adjustment_type, source, description,
  account_number, amount, included}); a failed read raises."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:loadPersistedTaxAdjustments")


def build_tax_adjustment_items(
  form: EntityType | None,
  trial_balance_rows: Sequence[Mapping[str, Any]],
  persisted_rows: Sequence[Mapping[str, Any]],
  register_deductible: Decimal | None,
) -> TaxAdjustmentItems:
  """buildTaxAdjustmentItems: the detected and manual items for a form ({sourceKey, source, adjustmentType, description,
  accountNumber, amount, included, and needsConfirmation and ink2sField where they apply}). `register_deductible` is what the
  underskottsregister says the year deducts, None without a register row: a saved manual figure that differs from it wins, and
  `deficit_overridden` says so."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:buildTaxAdjustmentItems")


def summarize_tax_adjustments(items: list[dict[str, Any]]) -> dict[str, Any]:
  """summarizeTaxAdjustments: {items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward, financialWriteDowns,
  dividends}."""
  raise PortStub("src/lib/reports/tax-adjustments.ts:summarizeTaxAdjustments")
