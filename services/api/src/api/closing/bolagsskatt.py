"""The year's bolagsskatt and the result it is computed on (src/lib/bokslut/tax-provision/bolagsskatt-calculator.ts,
result-before-tax.ts and income-tax-accounts.ts)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.money import from_double, round_ore
from api.reports import service as reports
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tax.ink2.balances import amount_of, closing_net_debit
from api.tax.ink2.corporate_tax import BOLAGSSKATT_RATE, bolagsskatt_on, taxable_result_in_whole_tens

# INK2R 3.25 Skatt på årets resultat, the amount INK2S 4.3a adds back.
_INCOME_TAX_MAPPING = next(mapping for mapping in INK2R_ACCOUNT_MAPPINGS if mapping.sru_code == "7528")

# BAS 88xx: bokslutsdispositioner.
_DISPOSITION_PREFIX = "88"


def is_income_tax_account(account_number: str) -> bool:
  """True for an income-tax account: one INK2 reads into 3.25 Skatt på årets resultat and adds back on INK2S 4.3a (BAS 8900-8989;
  899x is årets resultat). Read from the INK2 mapping, so the bolagsskatt and periodiseringsfond base and the declaration use
  one definition."""
  return is_account_in_mapping(account_number, _INCOME_TAX_MAPPING)


async def get_booked_bolagsskatt(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> Decimal:
  """The effective tax expense on 8910 for an open fiscal period. The trial balance already nets storno and correction entries,
  which makes this suitable as the idempotency check before a new tax voucher is posted."""
  # An open period has no closing entry, so 'include' and 'exclude-final' agree; 'include' is what Accounted reads.
  trial_balance = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  amount = sum((closing_net_debit(row) for row in trial_balance["rows"] if row["account_number"] == "8910"), Decimal(0))
  return round_ore(max(Decimal(0), amount))


async def read_year_result(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Decimal]:
  """The year's result as the declaration and the årsredovisning read it: the trial balance without the resultatavslut
  ('exclude-final', the view INK2R and the resultaträkning are built from). `beforeDispositions` is resultat efter finansiella
  poster, `beforeTax` the same with the booked dispositions in it.

  Every result account counts, whichever voucher booked it, because whatever the bokslut books carries source_type 'year_end':
  depreciation and dispositions, but also the stock count (49xx), pågående arbeten (3xxx), finance leases and the kontantmetod
  cut-off. No list of accounts here: a new voucher type joins the tax base the day it joins the declaration. The tax itself (the
  income-tax accounts, INK2 3.25) and årets resultat (899x) stay out.

  The bolagsskatt and the periodiseringsfond's 25 % cap (IL 30 kap 5 §) both start here: the result INK2S 4.1 starts from, with
  the tax added back (4.3a)."""
  trial_balance = await reports.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="exclude-final")
  before_dispositions = dispositions = Decimal(0)
  for row in trial_balance["rows"]:
    account = row["account_number"]
    if not "3" <= account < "9" or is_income_tax_account(account) or is_arets_resultat_account(account):
      continue
    if account.startswith(_DISPOSITION_PREFIX):
      dispositions -= closing_net_debit(row)
    else:
      before_dispositions -= closing_net_debit(row)
  return {"beforeDispositions": round_ore(before_dispositions), "beforeTax": round_ore(before_dispositions + dispositions)}


def calculate_bolagsskatt(input_: Mapping[str, Any]) -> dict[str, Any]:
  """Bolagsskatt 20,6 % on the company's taxable result, rounded down to a whole 10 SEK (IL 1 kap 7 §): resultat före skatt plus
  the adjustments. In a loss year no tax is proposed: the underskott is carried in INK2, not booked.

  `input_`: result_before_tax (after every disposition: the ledger's plus those proposed but not posted yet, so a previewed tax
  matches what the sequential commit books) and manual_adjustments, each a SEK amount:
    non_deductible_expenses          ej avdragsgilla kostnader: representation > schablon, böter, gåvor
    non_taxable_income               skattefria intäkter: näringsbetingad utdelning
    deficit_carryforward             outnyttjat underskott från föregående beskattningsår (INK2S 4.14 a), IL 40 kap. 2 §
    schablonintakt_periodiseringsfond
    uppraekning_periodiseringsfond   INK2S 4.6d
    other"""
  adjustments = input_.get("manual_adjustments") or {}
  result_before_tax = amount_of(input_["result_before_tax"])
  non_deductible, non_taxable, deficit, schablonintakt, uppraekning, other = (
    amount_of(adjustments.get(key))
    for key in (
      "non_deductible_expenses",
      "non_taxable_income",
      "deficit_carryforward",
      "schablonintakt_periodiseringsfond",
      "uppraekning_periodiseringsfond",
      "other",
    )
  )
  taxable_result = round_ore(result_before_tax + non_deductible - non_taxable - deficit + schablonintakt + uppraekning + other)
  clamped = taxable_result_in_whole_tens(taxable_result)
  tax = bolagsskatt_on(taxable_result)

  proposal: dict[str, Any] = {
    "kind": "bolagsskatt",
    "label": "Bolagsskatt 20,6 %",
    "description": "Skatt på årets skattemässiga resultat. Debet 8910, kredit 2512.",
    "amount": tax,
    "lines": [
      {"account_number": "8910", "debit_amount": tax, "credit_amount": 0, "line_description": f"Bolagsskatt 20,6 % på {clamped} kr"},
      {"account_number": "2512", "debit_amount": 0, "credit_amount": tax, "line_description": "Beräknad inkomstskatt"},
    ],
    "warnings": [],
    "computation": {
      "resultBeforeTax": result_before_tax,
      "nonDeductibleExpenses": non_deductible,
      "nonTaxableIncome": non_taxable,
      "deficitCarryforward": deficit,
      "schablonintaktPeriodiseringsfond": schablonintakt,
      "uppraekningPeriodiseringsfond": uppraekning,
      "otherAdjustments": other,
      "taxableResult": taxable_result,
      "taxableResultClamped": clamped,
      "taxRate": from_double(BOLAGSSKATT_RATE),
      "taxAmount": tax,
    },
  }
  if tax == 0:
    # Nothing to book, but the computation says why.
    proposal["lines"] = []
    proposal["description"] = (
      "Ingen skatt: året visar förlust eller noll resultat. Underskottet rullas in i nästa år (hanteras i INK2)."
      if taxable_result <= 0
      else "Skattemässigt resultat blev noll efter justeringar. Ingen skatt att boka."
    )
  return proposal
