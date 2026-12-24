"""INK2 declaration engine. Port of src/lib/reports/ink2/ink2-engine.ts.

Generates INK2 (huvudblankett), INK2R (räkenskapsschema), and INK2S (skattemässiga justeringar) for the juridiska personer
that file INK2: aktiebolag and ekonomiska föreningar (uses_ink2). Association-specific INK2S items (tax-exempt membership
fees on 4.5c and the matching non-deductible administration cost on 4.3c, Skatteverket "Deklarera för en ekonomisk
förening") are entered through the generic manual adjustments until dedicated tagging ships.

Account mappings follow the official BAS-to-SRU mapping from bas.se/kontoplaner/sru/ and Skatteverket field code spec.

INK2R contains the full balance sheet + income statement. INK2S auto-derives basic fields (result + tax -> taxable result),
as well as periodiseringsfond and överavskrivningar when those have been posted via the bokslut-dispositions calculators, and
the schablonintäkt on the opening periodiseringsfonder (4.6a) for räkenskapsår of whole months.

Balances come from generate_trial_balance, never from a raw journal scan, and the two sides of INK2R read DIFFERENT views of
the same period:

- Balance sheet: the closed books. After year-end the resultatavslut has moved årets resultat into 2099, so fritt eget
  kapital (7302) is only right when the closing verifikat is included.
- Income statement: the pre-closing books (closing_entry "exclude-final"). The resultatavslut zeroes every P&L account
  against 2099, so including it collapses the whole resultaträkning to zero, which then cascades into INK2S 7650/7651 and
  the taxable result. INK2 is always filed after bokslut, so that is the normal state, not an edge case.

"exclude-final" drops only the result transfer into equity (result_closing_entry_ids: the linked closing entry, or a
resultatavslut booked in the previous system or by hand): tax, depreciation and bokslutsdispositioner also carry source_type
'year_end' and must stay on the form (7525, 7528).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import asset_building_tax
from api.closing import service as closing
from api.companies.entity_type import is_entity_type, uses_ink2
from api.companies.org_number import company_identity_from
from api.money import js_round2, to_double
from api.reports import service as reports
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES, SignReclassificationId, select_reclassified_accounts
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, INK2AccountMapping, is_account_in_mapping
from api.tax.ink2.balances import amount_of, closing_net_debit, whole_kronor
from api.tax.ink2.corporate_tax import bolagsskatt_on
from api.tax.ink2.periodiseringsfond_uppraekning import (
  PeriodiseringsfondUppraekning,
  compute_periodiseringsfond_uppraekning,
  fond_movements_from_trial_balance,
  has_fond_reversal,
)
from api.tax.ink2.prior_year_deficit import prior_year_deficit, prior_year_deficit_warning
from api.tax.ink2.repository import Ink2Repository
from api.tax.ink2.sarskild_loneskatt_underlag import compute_sarskild_loneskatt_underlag
from api.tax.ink2.schablonintakt import compute_periodiseringsfond_schablonintakt
from api.tax.ink2.types import INK2R_ASSET_CODES, INK2R_EQUITY_LIABILITY_CODES, INK2R_INCOME_CODES, INK2R_SIGN_TWINS, BreakdownPost, INK2Declaration

# One mapping per SRU code: pinned by a test in tests/tax/test_ink2_account_mappings.py.
_MAPPING_BY_CODE = {mapping.sru_code: mapping for mapping in INK2R_ACCOUNT_MAPPINGS}

# INK2R posts each shared sign-reclassification rule moves between (from, to). The rules are shared with the K2 iXBRL
# årsredovisning so both statutory reports present the same balance sheet. A test pins that every rule's account range
# really does map to the `from` code.
_SIGN_RECLASSIFICATION_ROUTES: dict[SignReclassificationId, tuple[str, str]] = {
  "tax_account_credit_to_liability": ("7261", "7368"),
  "tax_liability_debit_to_receivable": ("7368", "7261"),
  "vat_liability_debit_to_receivable": ("7369", "7261"),
}

# Slack allowed before a difference counts as a real disagreement. Every INK2 field is truncated to whole kronor per SFL 22
# kap. 1 §, so a few öre of truncation residual can accumulate across the form legitimately.
_ROUNDING_TOLERANCE_KR = 2

# A few kronor between the booked tax and the tax on the declared överskott are the form's truncation: every field drops its
# öre, and a ten-krona floor can then fall one step lower. More than this is a tax booked on another base.
_BOOKED_TAX_TOLERANCE_KR = 3

_ONE_ORE = Decimal("0.01")


class Ink2DeclarationError(Exception):
  """The period or the company cannot have an INK2 declaration."""


@dataclass(frozen=True, slots=True)
class _Contribution:
  """One account's contribution to an SRU code, before orientation and truncation."""

  account_number: str
  account_name: str
  # Raw ledger balance, debit-positive.
  balance: Decimal


def check_balance_warning(total_assets: int, total_equity_liabilities: int) -> str | None:
  """The warning when the balance sheet totals differ beyond the expected rounding tolerance."""
  balance_diff = abs(total_assets - total_equity_liabilities)
  if balance_diff > _ROUNDING_TOLERANCE_KR and (total_assets > 0 or total_equity_liabilities > 0):
    return (
      f"Balansräkningen är inte i balans. Tillgångar: {total_assets} kr, Eget kapital och skulder: {total_equity_liabilities} kr "
      + f"(differens: {balance_diff} kr)."
    )
  return None


def _signed_balances(rows: Iterable[Mapping[str, Any]]) -> dict[str, Decimal]:
  """UB per account from a trial balance, debit-positive."""
  return {row["account_number"]: closing_net_debit(row) for row in rows}


def _find_mapping_for_account(account_number: str, saved_sru_code: str | None) -> INK2AccountMapping | None:
  for mapping in INK2R_ACCOUNT_MAPPINGS:
    if is_account_in_mapping(account_number, mapping):
      return mapping
  return _MAPPING_BY_CODE.get(saved_sru_code) if saved_sru_code else None


def _oriented_amount(balance: Decimal, mapping: INK2AccountMapping) -> Decimal:
  """Orient a raw ledger balance to the amount Skatteverket expects in the field. Every INK2R amount is reported positive
  when the post carries its normal balance; costs are positive on the income statement side."""
  # Credit-normal posts, and 'net' posts where positive means income, flip.
  return balance if mapping.normal_balance == "debit" else -balance


def _apply_sign_reclassifications(contributions: dict[str, list[_Contribution]], balance_sheet_balances: Mapping[str, Decimal], warnings: list[str]) -> None:
  """Relocate balance sheet accounts whose balance deviates from their post's normal side (1630 with a credit is a
  skatteskuld, 2641 with a debit is a fordran). Whole account rows move, so the per-account breakdown stays consistent with
  the post totals; for `net` rules the moved rows sum to the deviating net by construction because every account in range
  moves together."""
  for rule in SIGN_RECLASSIFICATION_RULES:
    from_code, to_code = _SIGN_RECLASSIFICATION_ROUTES[rule.id]
    moving = set(select_reclassified_accounts(rule, balance_sheet_balances))
    source = contributions.get(from_code, [])
    moved = [c for c in source if c.account_number in moving]
    if not moved:
      continue
    contributions[from_code] = [c for c in source if c.account_number not in moving]
    contributions[to_code] = [*contributions.get(to_code, []), *moved]
    warnings.append(rule.warning)


def _result_on_result_accounts(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """The result still sitting on the result accounts (BAS class 3-8, 899x included), credit-positive: profit is positive. In
  the closed books this is the part of årets resultat that no resultatavslut has moved into equity yet."""
  return js_round2(sum((-closing_net_debit(row) for row in rows if "3" <= row["account_number"] < "9"), Decimal(0)))


def _positive(amount: int) -> int:
  return max(amount, 0)


async def generate_ink2_declaration(
  session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str, *, prior_year_check: bool = True
) -> INK2Declaration:
  """The INK2 declaration of a fiscal period.

  `prior_year_check` reads last year's declaration to remind about an underskott missing from 4.14 a. Off for that inner
  read, so the check never walks further back than one year."""
  repository = Ink2Repository(session, company_id)
  period = await repository.fiscal_period(fiscal_period_id)
  if period is None:
    raise Ink2DeclarationError("Fiscal period not found")
  period_id: str = period["id"]
  period_start: str = period["period_start"]
  period_end: str = period["period_end"]

  settings = await repository.company_settings()
  identity = await company_identity_from(session, company_id, settings)
  entity_type = identity.entity_type
  if not is_entity_type(entity_type) or not uses_ink2(entity_type):
    raise Ink2DeclarationError("INK2 declaration is only for aktiebolag and ekonomisk förening (juridiska personer taxed under IL 65 kap. 10 §)")

  # The balance sheet reads the closed books, the income statement the pre-closing books. See the module docstring.
  tax_adjustments = await closing.load_tax_adjustment_snapshot(session, company_id, period_id, entity_type)
  closed_rows = (await reports.generate_trial_balance(session, company_id, period_id, closing_entry="include"))["rows"]
  pre_closing_rows = (await reports.generate_trial_balance(session, company_id, period_id, closing_entry="exclude-final"))["rows"]
  # INK2S 4.9: buildings, markanläggningar and mark on their tax plan.
  building_tax = await asset_building_tax.load_building_tax_adjustment(session, company_id, period)
  saved_sru_codes = await repository.saved_sru_codes()

  balance_sheet_balances = _signed_balances(closed_rows)
  income_balances = _signed_balances(pre_closing_rows)

  # How much of årets resultat the books have already moved into equity. The two views differ by exactly the result
  # transfers (ours, or one booked in the previous system or by hand), so what is still on the result accounts in the closed
  # view is the part not yet in 2099. Read as an amount, not a closed/open flag: a partial transfer (an öresutjämning
  # against 2099 in an open year) then moves exactly its own amount instead of switching the whole add-back off.
  unclosed_result = _result_on_result_accounts(closed_rows)
  # Compared in doubles, as Accounted does: a transfer of exactly one öre lands on either side of the threshold.
  result_transferred = abs(to_double(_result_on_result_accounts(pre_closing_rows)) - to_double(unclosed_result)) >= 0.01
  # Fully closed: nothing left on the result accounts, and either a transfer was found or our own year-end run linked one.
  # The link keeps the declared-versus-2099 alarm below alive when the pre-closing view fails to strip our closing (the two
  # views are then identical).
  result_closed_into_equity = abs(unclosed_result) <= _ROUNDING_TOLERANCE_KR and (result_transferred or bool(period["closing_entry_id"]))

  account_names: dict[str, str] = {row["account_number"]: row["account_name"] for row in [*closed_rows, *pre_closing_rows]}

  warnings: list[str] = []
  # The warnings that also refuse the SRU file (see INK2Declaration.sruBlockers).
  sru_blockers: list[str] = []

  # Collect each account's contribution to its SRU code, keeping the raw balance so a reclassified account can be
  # re-oriented under its new code.
  contributions: dict[str, list[_Contribution]] = {}
  for account_number in {**balance_sheet_balances, **income_balances}:
    # Skip 899x (årets resultat, resultat): 7450/7550 are calculated from the other posts, so a balance here would be
    # counted twice.
    if "8990" <= account_number <= "8999":
      continue

    sheet_balance = balance_sheet_balances.get(account_number, Decimal(0))
    income_balance = income_balances.get(account_number, Decimal(0))
    mapping = _find_mapping_for_account(account_number, saved_sru_codes.get(account_number))
    if mapping is None:
      has_balance = abs(sheet_balance) >= _ONE_ORE or abs(income_balance) >= _ONE_ORE
      if has_balance and "1" <= account_number[:1] <= "8":
        # Only warn for standard BAS range accounts that weren't mapped. The amount is then on no field, so the form cannot
        # be the books.
        unmapped_warning = (
          f"Konto {account_number} ({account_names.get(account_number) or 'okänt'}) kunde inte mappas till ett SRU-fält. Ange kontots "
          + "SRU-kod under Kontoplan, eller boka om beloppet till ett BAS-konto med SRU-kod, så kommer beloppet med i deklarationen."
        )
        warnings.append(unmapped_warning)
        sru_blockers.append(unmapped_warning)
      continue

    balance = income_balance if mapping.section == "income_statement" else sheet_balance
    if abs(balance) < _ONE_ORE:
      continue
    contributions.setdefault(mapping.sru_code, []).append(
      _Contribution(account_number, account_names.get(account_number) or f"Konto {account_number}", balance)
    )

  _apply_sign_reclassifications(contributions, balance_sheet_balances, warnings)

  ink2r: dict[str, int] = dict.fromkeys((*INK2R_ASSET_CODES, *INK2R_EQUITY_LIABILITY_CODES, *INK2R_INCOME_CODES), 0)
  breakdown: dict[str, BreakdownPost] = {code: {"accounts": [], "total": 0} for code in ink2r}
  for code, post_contributions in contributions.items():
    amounts = [_oriented_amount(c.balance, _MAPPING_BY_CODE[code]) for c in post_contributions]
    # The öre drop once, on the post's sum.
    ink2r[code] = whole_kronor(sum(amounts, Decimal(0)))
    breakdown[code] = {
      "accounts": [
        {"accountNumber": c.account_number, "accountName": c.account_name, "amount": whole_kronor(amount)}
        for c, amount in zip(post_contributions, amounts, strict=True)
      ],
      "total": ink2r[code],
    }

  # Rows with a plus box and a minus box: a negative net is filed as a positive amount in the minus-box field (BAS
  # kopplingstabell "Om netto -", e.g. lager decrease 7510, resultat från andelar 7518/7519/7530/7520).
  for positive, negative in INK2R_SIGN_TWINS:
    if ink2r[positive] >= 0:
      continue
    ink2r[negative] -= ink2r[positive]
    ink2r[positive] = 0
    breakdown[negative]["accounts"].extend({**account, "amount": -account["amount"]} for account in breakdown[positive]["accounts"])
    breakdown[negative]["total"] = ink2r[negative]
    breakdown[positive] = {"accounts": [], "total": 0}

  total_assets = sum(ink2r[code] for code in INK2R_ASSET_CODES)
  total_equity_liabilities = sum(ink2r[code] for code in INK2R_EQUITY_LIABILITY_CODES)

  # Operating result: revenue minus costs (costs are positive per Skatteverket convention).
  operating_result = sum(ink2r[code] for code in ("7410", "7411", "7412", "7413")) - sum(
    ink2r[code] for code in ("7510", "7511", "7512", "7513", "7514", "7515", "7516", "7517")
  )
  # Financial items: income minus costs.
  financial_items = sum(ink2r[code] for code in ("7414", "7415", "7423", "7416", "7417")) - sum(
    ink2r[code] for code in ("7518", "7519", "7530", "7520", "7521", "7522")
  )
  # Bokslutsdispositioner: subtract debit-normal, add credit-normal and net.
  bokslutsdispositioner = sum(ink2r[code] for code in ("7419", "7420", "7421", "7422")) - sum(ink2r[code] for code in ("7524", "7525", "7526", "7527"))

  # Skatt on årets resultat is positive on the form, so it is subtracted here.
  tax_amount = ink2r["7528"]
  arets_resultat = operating_result + financial_items + bokslutsdispositioner - tax_amount
  ink2r["7450"] = _positive(arets_resultat)
  ink2r["7550"] = _positive(-arets_resultat)

  # During an open fiscal year 2099 has no balance yet: the result exists only as the net of the income statement accounts,
  # so add it to make the balance sheet tie out. Once a resultatavslut is posted, 7302 already carries what it moved via
  # 2099; only the remainder still on the result accounts (zero after a full closing) is added, so årets resultat is never
  # counted twice.
  adjusted_equity_liabilities = total_equity_liabilities + (whole_kronor(unclosed_result) if result_transferred else arets_resultat)

  # INK2/SRU amounts are declared in whole kronor with ören omitted. Use the same whole-krona values in both the adjustment
  # fields and the tax result so the worksheet remains internally consistent.
  non_deductible_expenses = int(amount_of(tax_adjustments["nonDeductibleExpenses"]))
  non_taxable_income = int(amount_of(tax_adjustments["nonTaxableIncome"]))
  # 4.3b and 4.5b are parts of those totals filed on their own rows; the catch-all rows 4.3c and 4.5c take the rest, so the
  # rows still add up to exactly the totals the taxable result uses.
  financial_write_downs = min(non_deductible_expenses, int(amount_of(tax_adjustments.get("financialWriteDowns"))))
  dividends = min(non_taxable_income, int(amount_of(tax_adjustments.get("dividends"))))
  # 4.14 a: prior years' unused deficit, saved in the year-end flow. Deducted in full (IL 40 kap. 2 §); whatever the result
  # cannot absorb becomes this year's underskott on 4.16 and rolls forward again.
  deficit_carryforward = int(amount_of(tax_adjustments.get("deficitCarryforward")))
  # 4.9: the book depreciation and write-downs on fast egendom added back, the tax plan's deduction taken (IL 19-20 kap.),
  # filed net.
  building_adjustment = int(amount_of(building_tax["net"]))
  # 4.6a: schablonintäkt on the periodiseringsfonder held at the start of the year (IL 30 kap. 6 a §). Never booked, so it is
  # read off the opening balances; left at 0 with a warning when it cannot be settled.
  schablonintakt = compute_periodiseringsfond_schablonintakt(closed_rows, period_start, period_end)
  # 4.6d: the uppräkning on periodiseringsfonder återförda this year (set aside while bolagsskatten was higher). Never
  # booked; the fiscal years are read only when a fond fell over the year.
  fond_movements = fond_movements_from_trial_balance(closed_rows)
  uppraekning = (
    compute_periodiseringsfond_uppraekning(funds=fond_movements, period_start=period_start, fiscal_years=await repository.tax_year_spans())
    if has_fond_reversal(fond_movements)
    else PeriodiseringsfondUppraekning()
  )
  taxable_result = (
    arets_resultat
    + tax_amount
    + non_deductible_expenses
    - non_taxable_income
    + schablonintakt.amount
    + uppraekning.amount
    + building_adjustment
    - deficit_carryforward
  )

  # 1.4 / 1.5: the underlag för särskild löneskatt, read from the same pre-closing books as the resultaträkning.
  slp = compute_sarskild_loneskatt_underlag(pre_closing_rows)

  fiscal_year_fields = {"7011": period_start.replace("-", ""), "7012": period_end.replace("-", "")}
  ink2: dict[str, Any] = {
    **fiscal_year_fields,
    "7104": _positive(taxable_result),
    "7114": _positive(-taxable_result),
    "7132": slp.underlag,
    "7133": slp.negativt_underlag,
  }
  ink2s: dict[str, Any] = {
    **fiscal_year_fields,
    "7650": _positive(arets_resultat),
    "7750": _positive(-arets_resultat),
    "7651": tax_amount,
    "7652": financial_write_downs,
    "7653": non_deductible_expenses - financial_write_downs,
    "7753": dividends,
    "7754": non_taxable_income - dividends,
    "7654": schablonintakt.amount,
    "7673": uppraekning.amount,
    "7666": _positive(building_adjustment),
    "7765": _positive(-building_adjustment),
    "7763": deficit_carryforward,
    "7670": _positive(taxable_result),
    "7770": _positive(-taxable_result),
  }

  # An ekonomisk förening that deducts its membership fees (4.5c) must also add back the administration cost those fees cover
  # (4.3c); the ledger cannot split that cost out, so it stays a manual figure.
  items = tax_adjustments.get("items") or []
  membership_fees = next(
    (amount_of(i["amount"]) for i in items if i["sourceKey"] == f"account:{closing.MEMBERSHIP_FEE_ACCOUNT}" and i["included"] and amount_of(i["amount"]) > 0),
    None,
  )
  manual_non_deductible = next((amount_of(i["amount"]) for i in items if i["sourceKey"] == "manual:non_deductible_expenses"), Decimal(0))
  if membership_fees is not None and manual_non_deductible <= 0:
    warnings.append(
      f"Medlemsavgifter {int(membership_fees)} kr har tagits upp som ej skattepliktiga (INK2S 4.5c). De administrationskostnader som "
      + "avgifterna täcker är inte avdragsgilla och ska anges som ytterligare ej avdragsgilla kostnader (INK2S 4.3c) i bokslutets "
      + "skattemässiga justeringar."
    )

  # 4.14 a empty and no underskottsregister: say when last year's own declaration in the app ended in an underskott (never
  # entered for them).
  loss_register = tax_adjustments.get("lossRegister")
  if deficit_carryforward == 0 and not loss_register and prior_year_check:
    hint = await prior_year_deficit(session, company_id, period, lambda id_: generate_ink2_declaration(session, company_id, id_, prior_year_check=False))
    if hint is not None:
      warnings.append(prior_year_deficit_warning(hint))

  warnings += [*schablonintakt.warnings, *uppraekning.warnings, *building_tax["warnings"], *slp.warnings]

  # The year's bolagsskatt booked on 8910 against the tax on the överskott this form declares, computed the way the bokslut
  # books it. Apart, the årsredovisning and 2512 carry a tax worked out on another base (a run_year_end over a stale 8910, an
  # adjustment saved after the tax was booked), so one of the two is wrong. 8910 alone: 7528 also holds earlier years' tax
  # (8920) and deferred tax. Quiet in an open year whose tax is not booked yet.
  booked_year_tax = whole_kronor(income_balances.get("8910", Decimal(0)))
  if booked_year_tax != 0 or period["is_closed"]:
    tax_on_declared = bolagsskatt_on(taxable_result)
    if abs(booked_year_tax - tax_on_declared) > _BOOKED_TAX_TOLERANCE_KR:
      warnings.append(
        f"Bokförd skatt på årets resultat (konto 8910) är {booked_year_tax} kr, men 20,6 % av överskottet i punkt 1.1 ({ink2['7104']} kr) är "
        + f"{tax_on_declared} kr. Skatten är bokförd på ett annat underlag än deklarationen: rätta skatten i bokslutet (Dispositioner) eller "
        + "de skattemässiga justeringarna innan deklarationen och årsredovisningen lämnas in."
      )

  # The underskottsregister's spärrar are netted into the 4.14 a deducted above: the taxable result is right, but
  # Skatteverket's form takes the whole deficit on 4.14 a with the reductions on 4.14 b and 4.14 c (4.14 c also on 1.2),
  # which this form does not carry yet.
  register_row = loss_register["row"] if loss_register and not loss_register["overridden"] else None
  if register_row and (amount_of(register_row["amountBlockReduction"]) > 0 or amount_of(register_row["groupBlockReduction"]) > 0):
    brought_forward, amount_block, group_block = (
      int(amount_of(register_row[key])) for key in ("broughtForward", "amountBlockReduction", "groupBlockReduction")
    )
    warnings.append(
      f"Underskottsregistret har spärrade belopp, så punkt 4.14 a visar underskottet netto ({deficit_carryforward} kr). I deklarationen ska "
      + f"4.14 a vara {brought_forward} kr, 4.14 b {amount_block} kr och 4.14 c {group_block} kr (4.14 c även i punkt 1.2). Ange dem i "
      + "Skatteverkets e-tjänst."
    )

  if not period["is_closed"]:
    warnings.append("Räkenskapsåret är inte stängt; deklarationen kan genereras, men siffrorna kan ändras om fler bokföringar görs.")
  elif result_transferred and abs(unclosed_result) > _ROUNDING_TOLERANCE_KR:
    # A closed year whose resultatavslut (typically one imported from the previous system) moved only part of the result into
    # equity. The add-back above keeps the balance sheet tied, so say it out loud.
    warnings.append(
      f"Räkenskapsåret är stängt men {whole_kronor(unclosed_result)} kr av årets resultat finns kvar på resultatkontona och har inte förts över "
      + "till eget kapital. Kontrollera bokslutsverifikationen innan deklarationen lämnas in."
    )

  if total_assets == 0 and total_equity_liabilities == 0 and ink2r["7410"] == 0:
    warnings.append("Inga bokförda transaktioner hittades för perioden.")

  balance_warning = check_balance_warning(total_assets, adjusted_equity_liabilities)
  if balance_warning:
    warnings.append(balance_warning)
    sru_blockers.append(balance_warning)

  # Cross-surface self-check. When the year is closed, the resultaträkning the form reports must equal the årets resultat the
  # books actually carry on 2099, which is also the figure the fastställda årsredovisningen shows. Mirrors the equivalent
  # check in the iXBRL K2 mapper so both statutory reports catch the same disagreement: a form that reports 0 kr against a
  # booked result still ties out its balance sheet on its own.
  if result_closed_into_equity:
    booked_result = whole_kronor(-balance_sheet_balances.get("2099", Decimal(0)))
    if abs(booked_result - arets_resultat) > _ROUNDING_TOLERANCE_KR:
      result_warning = (
        f"Årets resultat enligt resultaträkningen ({arets_resultat} kr) stämmer inte med det bokförda resultatet på konto 2099 "
        + f"({booked_result} kr). Deklarationen stämmer då inte med det fastställda bokslutet."
      )
      warnings.append(result_warning)
      sru_blockers.append(result_warning)

  company = settings or {}
  return {
    "fiscalYear": {"id": period_id, "name": period["name"], "start": period_start, "end": period_end, "isClosed": period["is_closed"]},
    "ink2": ink2,
    "ink2r": ink2r,
    "ink2s": ink2s,
    "breakdown": breakdown,
    "totals": {
      "totalAssets": total_assets,
      "totalEquityLiabilities": adjusted_equity_liabilities,
      "operatingResult": operating_result,
      "aretsResultat": arets_resultat,
    },
    "companyInfo": {
      "companyName": company.get("company_name") or "Okänt företag",
      "orgNumber": identity.org_number,
      "entityType": entity_type,
      "addressLine1": company.get("address_line1") or None,
      "postalCode": company.get("postal_code") or None,
      "city": company.get("city") or None,
      "email": company.get("email") or None,
    },
    # The reasons the file is refused come first, as on the NE-bilaga.
    "warnings": [*sru_blockers, *(warning for warning in warnings if warning not in sru_blockers)],
    "sruBlockers": sru_blockers,
  }
