"""The year's skattemässiga justeringar with the underskottsregister (src/lib/bokslut/tax-provision/tax-adjustment-service.ts).

Stub (PLAN 4.10): closing.api.08 ports the file."""

from typing import Any

from api.common.port_stub import PortStub

# src/lib/reports/tax-adjustments.ts MEMBERSHIP_FEE_ACCOUNT, re-exported by tax-adjustment-service.ts (value stub, RULINGS 1).
MEMBERSHIP_FEE_ACCOUNT = "3901"


async def load_tax_adjustment_snapshot(session: Any, company_id: Any, fiscal_period_id: str, entity_type: Any = None) -> dict[str, Any]:
  """{items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward} (amounts as Decimal), at f55bc8614 also
  financialWriteDowns and dividends (the parts of the two totals filed on 4.3b and 4.5b) and, where the
  underskottsregister is on, lossRegister {row: {broughtForward, amountBlockReduction, groupBlockReduction, ...} | None,
  overridden}. Each item: {sourceKey, source, adjustmentType, description, accountNumber, amount, included}."""
  raise PortStub("src/lib/bokslut/tax-provision/tax-adjustment-service.ts:loadTaxAdjustmentSnapshot")


async def save_tax_adjustments(session: Any, company_id: Any, fiscal_period_id: str, user_id: Any, input_: dict[str, Any]) -> None:
  """Raises with 'locked for tax adjustments' when the period no longer takes them."""
  raise PortStub("src/lib/bokslut/tax-provision/tax-adjustment-service.ts:saveTaxAdjustments")
