"""Tax adjustments the books themselves give (port of src/lib/reports/tax-adjustments.ts): the BAS accounts the chart names as not
deductible or not taxable, read from every voucher of the year but the resultatavslut, and the figures saved for the year in
fiscal_period_tax_adjustments. INK2S (4.3b/c, 4.5b/c) and the NE-bilaga (R13, R14) read this one detection. The year-end block
(api.closing.tax_adjustments) adds the underskottsregister on top and saves the user's choices."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies.entity_type import EntityType, resolve_company_entity_type, supports_member_capital
from api.money import equal_ore, round_ore
from api.reports.repository import ReportRepository
from api.reports.trial_balance import generate_trial_balance

type TaxAdjustmentType = Literal["non_deductible_expense", "non_taxable_income", "deficit_carryforward"]
"""deficit_carryforward is INK2S 4.14 a: outnyttjat underskott från föregående beskattningsår (IL 40 kap. 2 §)."""

_ZERO = Decimal(0)

# Every BAS account the chart itself names as not deductible, and its tax-free interest: ticked whenever it carries a balance.
# Skattefria traktamenten and bilersättningar (73xx) are not here: tax-free for the employee, deductible for the company.
_NON_DEDUCTIBLE_EXPENSES = {
  "5982": "Ej avdragsgill sponsring",
  "6072": "Representation, ej avdragsgill",
  "6342": "Lämnade skadestånd, ej avdragsgilla",
  "6392": "Övriga riskkostnader, ej avdragsgilla",
  "6982": "Föreningsavgifter, ej avdragsgilla",
  "6992": "Övriga externa kostnader, ej avdragsgilla",
  "7622": "Sjuk- och hälsovård, ej avdragsgill",
  "7623": "Sjukvårdsförsäkring, ej avdragsgill",
  "7632": "Personalrepresentation, ej avdragsgill",
  "8423": "Räntekostnader för skatter och avgifter",
}
_NON_TAXABLE_INCOME = {
  "8254": "Skattefria ränteintäkter, långfristiga tillgångar",
  "8314": "Skattefria ränteintäkter",
}
# Write-downs of financial assets are added back on INK2S 4.3b (Skatteverket, ställningstagande 2022-10-27): a deductible one arises
# only in a few cases, such as a placement held as a lagertillgång, which the description names.
_FINANCIAL_WRITE_DOWNS = {
  "8070": "Nedskrivningar av andelar i och långfristiga fordringar hos koncernföretag",
  "8072": "Nedskrivningar av andelar i dotterföretag",
  "8076": "Nedskrivningar av långfristiga fordringar hos moderföretag",
  "8077": "Nedskrivningar av långfristiga fordringar hos dotterföretag",
  "8170": "Nedskrivningar av andelar i och långfristiga fordringar hos intresseföretag m.fl.",
  "8171": "Nedskrivningar av andelar i intresseföretag",
  "8172": "Nedskrivningar av långfristiga fordringar hos intresseföretag",
  "8173": "Nedskrivningar av andelar i gemensamt styrda företag",
  "8174": "Nedskrivningar av långfristiga fordringar hos gemensamt styrda företag",
  "8176": "Nedskrivningar av andelar i övriga företag med ägarintresse",
  "8177": "Nedskrivningar av långfristiga fordringar hos övriga företag med ägarintresse",
  "8270": "Nedskrivningar av innehav av andelar i och långfristiga fordringar hos andra företag",
  "8271": "Nedskrivningar av andelar i andra företag",
  "8272": "Nedskrivningar av långfristiga fordringar hos andra företag",
  "8273": "Nedskrivningar av övriga värdepapper hos andra företag",
  "8370": "Nedskrivningar av kortfristiga placeringar",
}
# A write-down added back when it was made is not taxed when it is reversed: 4.5c.
_FINANCIAL_WRITE_DOWN_REVERSALS = {
  "8080": "Återföringar av nedskrivningar av andelar i och långfristiga fordringar hos koncernföretag",
  "8082": "Återföringar av nedskrivningar av andelar i dotterföretag",
  "8086": "Återföringar av nedskrivningar av långfristiga fordringar hos moderföretag",
  "8087": "Återföringar av nedskrivningar av långfristiga fordringar hos dotterföretag",
  "8180": "Återföringar av nedskrivningar av andelar i och långfristiga fordringar hos intresseföretag m.fl.",
  "8181": "Återföringar av nedskrivningar av andelar i intresseföretag",
  "8182": "Återföringar av nedskrivningar av långfristiga fordringar hos intresseföretag",
  "8183": "Återföringar av nedskrivningar av andelar i gemensamt styrda företag",
  "8184": "Återföringar av nedskrivningar av långfristiga fordringar hos gemensamt styrda företag",
  "8186": "Återföringar av nedskrivningar av andelar i övriga företag med ägarintresse",
  "8187": "Återföringar av nedskrivningar av långfristiga fordringar hos övriga företag med ägarintresse",
  "8280": "Återföringar av nedskrivningar av andelar i och långfristiga fordringar hos andra företag",
  "8281": "Återföringar av nedskrivningar av andelar i andra företag",
  "8282": "Återföringar av nedskrivningar av långfristiga fordringar hos andra företag",
  "8283": "Återföringar av nedskrivningar av övriga värdepapper i andra företag",
  "8380": "Återföringar av nedskrivningar av kortfristiga placeringar",
}
# A dividend on a näringsbetingad andel is not taxed (IL 24 kap. 33, 35 and 40 §§), which the ledger cannot tell: each account is
# offered to an aktiebolag unticked, and ticking it is the user's confirmation (crm#1726).
_DIVIDENDS_ON_SHARES = {
  "8010": "Utdelning på andelar i koncernföretag",
  "8012": "Utdelning på andelar i dotterföretag",
  "8110": "Utdelningar på andelar i intresseföretag m.fl.",
  "8111": "Utdelningar på andelar i intresseföretag",
  "8112": "Utdelningar på andelar i gemensamt styrda företag",
  "8113": "Utdelningar på andelar i övriga företag med ägarintresse",
  "8210": "Utdelningar på andelar i andra företag",
  "8212": "Utdelningar, andra företag",
}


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


def _detected(names: Mapping[str, str], adjustment_type: TaxAdjustmentType, suffix: str = "", **more: Any) -> tuple[DetectedTaxAdjustmentAccount, ...]:
  return tuple(DetectedTaxAdjustmentAccount(account, f"account:{account}", adjustment_type, name + suffix, **more) for account, name in names.items())


DETECTED_TAX_ADJUSTMENT_ACCOUNTS = (
  *_detected(_NON_DEDUCTIBLE_EXPENSES, "non_deductible_expense"),
  *_detected(_NON_TAXABLE_INCOME, "non_taxable_income"),
  *_detected(_FINANCIAL_WRITE_DOWNS, "non_deductible_expense", ", ej avdragsgill utom för lagertillgångar (INK2S 4.3b)", ink2s_field="7652"),
  *_detected(_FINANCIAL_WRITE_DOWN_REVERSALS, "non_taxable_income", ", ej skattepliktig när nedskrivningen inte drogs av"),
)

MEMBERSHIP_FEE_ACCOUNT = "3901"
"""Membership fees of an ekonomisk förening are not taxable income for it (4.5c). The matching administration cost (4.3c) cannot be
derived from the ledger, so the wizard asks for it as a manual adjustment."""

_EKONOMISK_FORENING_ACCOUNTS = _detected({MEMBERSHIP_FEE_ACCOUNT: "Medlemsavgifter, ej skattepliktiga (INK2S 4.5c)"}, "non_taxable_income")
_DIVIDEND_ON_SHARES_ACCOUNTS = _detected(
  _DIVIDENDS_ON_SHARES, "non_taxable_income", ", skattefri om andelarna är näringsbetingade", ink2s_field="7753", included_by_default=False
)


class ManualTaxAdjustment(NamedTuple):
  source_key: str
  adjustment_type: TaxAdjustmentType
  description: str


MANUAL_ADJUSTMENTS = (
  ManualTaxAdjustment("manual:non_deductible_expenses", "non_deductible_expense", "Ytterligare ej avdragsgilla kostnader"),
  ManualTaxAdjustment("manual:non_taxable_income", "non_taxable_income", "Ej skattepliktiga intäkter"),
  # INK2S 4.14 a (SRU 7763), so a company that imported only its recent years can still carry the deficit.
  ManualTaxAdjustment("manual:deficit_carryforward", "deficit_carryforward", "Outnyttjat underskott från föregående beskattningsår"),
)


def detected_tax_adjustment_accounts(entity_type: EntityType | None) -> Sequence[DetectedTaxAdjustmentAccount]:
  """detectedTaxAdjustmentAccounts: the detected-account rules for a legal form; the base list applies to every form."""
  if entity_type is not None and supports_member_capital(entity_type):
    return (*DETECTED_TAX_ADJUSTMENT_ACCOUNTS, *_EKONOMISK_FORENING_ACCOUNTS)
  if entity_type == "aktiebolag":
    return (*DETECTED_TAX_ADJUSTMENT_ACCOUNTS, *_DIVIDEND_ON_SHARES_ACCOUNTS)
  return DETECTED_TAX_ADJUSTMENT_ACCOUNTS


async def resolve_form_for_adjustments(session: AsyncSession, company_id: UUID, entity_type: EntityType | None = None) -> EntityType | None:
  """resolveFormForAdjustments: the form given, else the company's. A failed lookup raises: the form-neutral rules would drop 3901
  for an ekonomisk förening."""
  return entity_type or await resolve_company_entity_type(session, company_id)


async def load_tax_adjustment_trial_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> dict[str, Any]:
  """loadTaxAdjustmentTrialBalance: every voucher of the year but the resultatavslut. A bokslut voucher can carry a non-deductible
  cost too, such as an accrued representation invoice."""
  return await generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="exclude-final")


async def load_persisted_tax_adjustments(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> list[dict[str, Any]]:
  """loadPersistedTaxAdjustments: the year's saved choices and manual figures ({source_key, adjustment_type, source, description,
  account_number, amount, included}); a failed read raises."""
  return await ReportRepository(session).tax_adjustments(company_id, fiscal_period_id)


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
  persisted = {row["source_key"]: row for row in persisted_rows}
  balances = {row["account_number"]: row["closing_debit"] - row["closing_credit"] for row in trial_balance_rows}

  items: list[dict[str, Any]] = []
  for account in detected_tax_adjustment_accounts(form):
    # Always the positive balance in the account's own direction: an expense on the debit side, an income on the credit side.
    balance = balances.get(account.account_number, _ZERO)
    amount = round_ore(max(_ZERO, -balance if account.adjustment_type == "non_taxable_income" else balance))
    saved = persisted.get(account.source_key)
    items.append(
      {
        "sourceKey": account.source_key,
        "source": "detected",
        "adjustmentType": account.adjustment_type,
        "description": account.description,
        "accountNumber": account.account_number,
        "amount": amount,
        "included": saved["included"] if saved else account.included_by_default and amount > 0,
        **({} if account.included_by_default else {"needsConfirmation": True}),
        **({"ink2sField": account.ink2s_field} if account.ink2s_field else {}),
      }
    )

  overridden = False
  for manual in MANUAL_ADJUSTMENTS:
    saved = persisted.get(manual.source_key)
    amount = round_ore(max(_ZERO, saved["amount"])) if saved else _ZERO
    if manual.adjustment_type == "deficit_carryforward" and register_deductible is not None:
      overridden = amount > 0 and not equal_ore(amount, register_deductible)
      if not overridden:
        amount = register_deductible
    items.append(
      {
        "sourceKey": manual.source_key,
        "source": "manual",
        "adjustmentType": manual.adjustment_type,
        "description": manual.description,
        "accountNumber": None,
        "amount": amount,
        "included": amount > 0,
      }
    )
  return TaxAdjustmentItems(items, overridden)


def summarize_tax_adjustments(items: list[dict[str, Any]]) -> dict[str, Any]:
  """summarizeTaxAdjustments: {items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward, financialWriteDowns,
  dividends}. The last two are the parts of the first two filed on INK2S 4.3b and 4.5b."""

  def total(key: str, value: str) -> Decimal:
    return round_ore(sum((item["amount"] for item in items if item["included"] and item.get(key) == value), _ZERO))

  return {
    "items": items,
    "nonDeductibleExpenses": total("adjustmentType", "non_deductible_expense"),
    "nonTaxableIncome": total("adjustmentType", "non_taxable_income"),
    "deficitCarryforward": total("adjustmentType", "deficit_carryforward"),
    "financialWriteDowns": total("ink2sField", "7652"),
    "dividends": total("ink2sField", "7753"),
  }


async def load_booked_tax_adjustments(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: str, form: EntityType, trial_balance_rows: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
  """loadBookedTaxAdjustments: the adjustments a form without an underskottsregister files (the NE-bilaga's R13 and R14). Pass the
  declaration's own exclude-final trial balance rows to read the books once."""
  if trial_balance_rows is None:
    trial_balance_rows = (await load_tax_adjustment_trial_balance(session, company_id, fiscal_period_id))["rows"]
  persisted = await load_persisted_tax_adjustments(session, company_id, fiscal_period_id)
  return summarize_tax_adjustments(build_tax_adjustment_items(form, trial_balance_rows, persisted, None).items)
