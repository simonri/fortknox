"""The year's skattemässiga justeringar with the underskottsregister (src/lib/bokslut/tax-provision/tax-adjustment-service.ts).

Which BAS accounts are adjusted, and how, is api.reports.tax_adjustments, so the NE-bilaga reads the same rule; this module adds the
register and the save."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.closing import loss_carryforward, repository
from api.common.switches.loss_carryforward_switch import loss_carryforward_enabled_for
from api.companies.entity_type import EntityType, uses_ink2
from api.money import equal_ore, round_ore
from api.reports import tax_adjustments as ledger
from api.reports.tax_adjustments import MEMBERSHIP_FEE_ACCOUNT

__all__ = ["MEMBERSHIP_FEE_ACCOUNT", "load_tax_adjustment_snapshot", "save_tax_adjustments"]


async def load_tax_adjustment_snapshot(session: AsyncSession, company_id: UUID, fiscal_period_id: str, entity_type: EntityType | None = None) -> dict[str, Any]:
  """{items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward, financialWriteDowns, dividends} and, where the
  underskottsregister is open, lossRegister {row, overridden}. The register (IL 40 kap.) is read only where its switch is on and the
  form files INK2; everywhere else INK2S 4.14 a is the manual entry alone.

  With a register row for the year, 4.14 a is the register's, less the spärrar on 4.14 b and c; a saved manual figure that differs
  from it is an override and wins, and the snapshot says so."""
  form = await ledger.resolve_form_for_adjustments(session, company_id, entity_type)
  register_open = form is not None and loss_carryforward_enabled_for(str(company_id)) and uses_ink2(form)
  trial_balance = await ledger.load_tax_adjustment_trial_balance(session, company_id, fiscal_period_id)
  persisted = await ledger.load_persisted_tax_adjustments(session, company_id, fiscal_period_id)
  register = await loss_carryforward.load_register_deficit(session, company_id, fiscal_period_id) if register_open else None

  items, overridden = ledger.build_tax_adjustment_items(form, trial_balance["rows"], persisted, register["deductible"] if register else None)
  snapshot = ledger.summarize_tax_adjustments(items)
  return {**snapshot, "lossRegister": {"row": register, "overridden": overridden}} if register_open else snapshot


async def save_tax_adjustments(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, user_id: UUID, input_: Mapping[str, Any], entity_type: EntityType | None = None
) -> None:
  """Save the wizard's choices: `input_` is {manualAdjustments {nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward},
  detectedAccounts (account number to ticked; an account left out is excluded)}. Raises with 'locked for tax adjustments' when the
  period no longer takes them."""
  form = await ledger.resolve_form_for_adjustments(session, company_id, entity_type)
  current = await load_tax_adjustment_snapshot(session, company_id, fiscal_period_id, form)
  manual, ticked = input_["manualAdjustments"], input_["detectedAccounts"]
  deficit = manual["deficitCarryforward"]
  # The figure the register already gives is not stored as an override, so a later change in the register flows into this year.
  register = (current.get("lossRegister") or {}).get("row")
  if register and equal_ore(round_ore(deficit), register["deductible"]):
    deficit = 0

  detected = {item["sourceKey"]: item["amount"] for item in current["items"] if item["source"] == "detected"}
  rows: list[dict[str, Any]] = [
    {
      "adjustment_type": account.adjustment_type,
      "source": "detected",
      "source_key": account.source_key,
      "description": account.description,
      "account_number": account.account_number,
      "amount": detected.get(account.source_key, 0),
      "included": ticked.get(account.account_number, False),
    }
    for account in ledger.detected_tax_adjustment_accounts(form)
  ]
  rows += [
    {
      "adjustment_type": adjustment_type,
      "source": "manual",
      "source_key": source_key,
      "description": description,
      "account_number": None,
      "amount": round_ore(amount),
      "included": amount > 0,
    }
    for adjustment_type, source_key, description, amount in (
      ("non_deductible_expense", "manual:non_deductible_expenses", "Ytterligare ej avdragsgilla kostnader", manual["nonDeductibleExpenses"]),
      ("non_taxable_income", "manual:non_taxable_income", "Ej skattepliktiga intäkter", manual["nonTaxableIncome"]),
      ("deficit_carryforward", "manual:deficit_carryforward", "Outnyttjat underskott från föregående beskattningsår", deficit),
    )
  ]
  scope = {"company_id": company_id, "user_id": user_id, "fiscal_period_id": UUID(str(fiscal_period_id))}
  try:
    async with session.begin_nested():
      await repository.upsert_tax_adjustments(session, [{**scope, **row} for row in rows])
  except DBAPIError as error:
    raise RuntimeError(f"Failed to save tax adjustments: {pg_error_message(error)}") from error
