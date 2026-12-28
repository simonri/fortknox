"""INK3 underlag (Inkomstdeklaration 3, ideell förening): per-ruta values for INK3R (balance sheet and both income statement
columns), INK3S and INK3SUF, for the user to type into Skatteverket's e-tjänst (port of src/lib/reports/ink3/ink3-engine.ts).
Nothing is filed from here and no SRU file is built.

What is filled from the books and what is the user's:
- INK3R balance sheet (5.1-5.21): the closed books, BAS INK3R coupling, with the sign reclassification every statutory balance
  sheet shares.
- INK3R "enligt redovisningen" (6.1-6.19): the books before the resultatavslut, like INK2R (the closing verifikat would zero them).
- INK3R "som ska tas upp/dras av": the per-account treatment the company sets. A taxable account counts in full, an exempt one not
  at all, and a shared or unclassified account leaves the ruta waiting for the user's figure.
- 6.20, 6.21, 7.1, 7.2, 7.9 and 7.10 are the blankett's own sums.
- 7.5a: the schablonintäkt on the periodiseringsfonder at the start of the year, from the rate table of INK2S 4.6a.
- Everything else on INK3S, and all of INK3SUF, is entered by the user. Any ruta except the sums can be overridden.

Whether the förening is allmännyttig is the user's statement, never the product's; it decides only whether INK3SUF belongs in the
underlag."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import service as closing
from api.common.js_json import js_key_order
from api.common.zod import js_trim
from api.companies.entity_type import files_income_return, resolve_company_entity_type, result_closing_accounts
from api.money import sum_ore, to_double, whole_krona_percentage
from api.reports import trial_balance
from api.reports.ink3.account_mapping import FieldTarget, NetTarget, ResultTarget, ink3_account_target
from api.reports.ink3.field_table import Ink3FieldTable, ink3_beskattningsperiod, resolve_ink3_field_table
from api.reports.ink3.inputs import load_ink3_inputs
from api.reports.ink3.layout import (
  INK3_DERIVED_CODES,
  INK3_EXCLUSIVE_PAIRS,
  INK3R_BOOKKEEPING_RESULT,
  INK3R_TAXABLE_RESULT,
  INK3S_CARRIED_RESULT,
  INK3S_PFOND_SCHABLON,
  INK3S_SURPLUS,
  ResultCodes,
  ink3_layout,
)
from api.reports.ink3.types import (
  Ink3AccountLine,
  Ink3ClassifiableAccount,
  Ink3Field,
  Ink3FieldSource,
  Ink3Inputs,
  Ink3NeedsInputReason,
  Ink3Result,
  Ink3Treatment,
  Ink3Underlag,
)
from api.reports.repository import ReportRepository
from api.reports.sign_reclassification import SIGN_RECLASSIFICATION_RULES, SignReclassificationId, select_reclassified_accounts
from api.tax.ink2.balances import HALF_ORE, amount_of, closing_net_debit, whole_kronor

_ZERO = Decimal(0)

# INK3R boxes each shared sign-reclassification rule moves between (from, to); the rules are shared with INK2R and the K2
# årsredovisning.
INK3R_SIGN_RECLASSIFICATION_ROUTES: dict[SignReclassificationId, tuple[str, str]] = {
  "tax_account_credit_to_liability": ("8728", "8741"),
  "tax_liability_debit_to_receivable": ("8741", "8728"),
  "vat_liability_debit_to_receivable": ("8743", "8728"),
}

# Truncation residue allowed before two whole-krona totals disagree (SFL 22 kap. 1 §).
_ROUNDING_TOLERANCE_KR = 2


class Ink3WrongLegalFormError(Exception):
  code = "TAX_DECL_INK3_WRONG_LEGAL_FORM"
  name = "Ink3WrongLegalFormError"

  def __init__(self) -> None:
    super().__init__("INK3-underlaget gäller bara ideella föreningar.")


@dataclass(frozen=True, slots=True)
class _Contribution:
  account_number: str
  account_name: str
  # Raw ledger balance, debit-positive.
  balance: Decimal


class _Boxes:
  """What the accounts add up to in each box, with the account lines behind it."""

  def __init__(self) -> None:
    self._sums: defaultdict[str, Decimal] = defaultdict(Decimal)
    self.lines: defaultdict[str, list[Ink3AccountLine]] = defaultdict(list)

  def add(self, code: str, account: _Contribution, amount: Decimal, treatment: Ink3Treatment | None) -> None:
    self._sums[code] += amount
    self.lines[code].append(
      {"accountNumber": account.account_number, "accountName": account.account_name, "amount": whole_kronor(amount), "treatment": treatment}
    )

  def value(self, code: str) -> int:
    return whole_kronor(self._sums[code])


@dataclass(frozen=True, slots=True)
class Ink3EngineInput:
  table: Ink3FieldTable
  inputs: Ink3Inputs
  closed_rows: Sequence[Mapping[str, Any]]
  pre_closing_rows: Sequence[Mapping[str, Any]]
  # The legal form's closing account (årets resultat), for the cross-check.
  closing_account: str | None
  # Periodiseringsfonder with their opening balances, for 7.5a.
  fonder: Sequence[Mapping[str, Any]]
  # The calendar year the räkenskapsår ends in: keys the schablonintäkt rate.
  closing_year: int
  is_closed: bool
  has_linked_closing_entry: bool


def _result_on_result_accounts(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """The result still on the result accounts, credit-positive (profit positive)."""
  return sum_ore(-closing_net_debit(row) for row in rows if "3" <= row["account_number"] < "9")


def _balance_contributions(
  balances: Mapping[str, Decimal], contributions: Mapping[str, list[_Contribution]], warnings: list[str]
) -> dict[str, list[_Contribution]]:
  """The balance sheet's accounts by box after the shared sign reclassification: a credit 1630 is a skatteskuld, a debit 25xx or
  26xx a fordran. Whole account rows move."""
  boxes = dict(contributions)
  for rule in SIGN_RECLASSIFICATION_RULES:
    from_code, to_code = INK3R_SIGN_RECLASSIFICATION_ROUTES[rule.id]
    moving = set(select_reclassified_accounts(rule, balances))
    source = boxes.get(from_code, [])
    moved = [c for c in source if c.account_number in moving]
    if not moved:
      continue
    boxes[from_code] = [c for c in source if c.account_number not in moving]
    boxes[to_code] = [*boxes.get(to_code, []), *moved]
    warnings.append(rule.warning)
  return boxes


def _schablonintakt(closing_year: int, fonder: Sequence[Mapping[str, Any]], warnings: list[str]) -> int | None:
  """7.5a: the schablonintäkt on the fonder at the start of the year; None when the year has no rate."""
  amount: int | None = None
  try:
    rate = closing.resolve_schablonintakt_rate(closing_year, [dict(fond) for fond in fonder])
    base = sum_ore(max(_ZERO, amount_of(fond["opening_balance"])) for fond in fonder)
    amount = int(whole_krona_percentage(base, rate * 100)) if rate else 0
  except closing.SchablonintaktRateNotConfiguredError:
    warnings.append(f"Räntesatsen för schablonintäkt på periodiseringsfonder för {closing_year} är inte inlagd. Ange beloppet i ruta 7.5a själv.")
  if any(amount_of(fond["balance"]) < amount_of(fond["opening_balance"]) - HALF_ORE for fond in fonder):
    warnings.append("En periodiseringsfond har återförts under året. Kontrollera om ett uppräknat belopp ska tas upp i ruta 7.5c.")
  return amount


def _is_amount(value: Any) -> bool:
  return isinstance(value, int | float) and not isinstance(value, bool)


def compute_ink3_underlag(given: Ink3EngineInput) -> Ink3Result:
  """computeInk3Underlag: trial balances, inputs and fonder in, every field out. Apart from the database reads, so fixtures can
  drive it directly."""
  table, inputs = given.table, given.inputs
  layout = ink3_layout(table)
  treatments = inputs["accountTreatments"]
  warnings: list[str] = []

  sheet_balances = {row["account_number"]: closing_net_debit(row) for row in given.closed_rows}
  income_balances = {row["account_number"]: closing_net_debit(row) for row in given.pre_closing_rows}
  names = {row["account_number"]: row["account_name"] for row in (*given.closed_rows, *given.pre_closing_rows)}

  # Each account's contribution.
  contributions: defaultdict[str, list[_Contribution]] = defaultdict(list)
  by_field: list[tuple[_Contribution, str]] = []
  by_net: defaultdict[NetTarget, list[_Contribution]] = defaultdict(list)
  unmapped: list[str] = []
  for number in sorted({*sheet_balances, *income_balances}):
    if not "1" <= number[:1] <= "8":
      continue
    on_balance_sheet = number[0] in "12"
    balance = (sheet_balances if on_balance_sheet else income_balances).get(number, _ZERO)
    target = ink3_account_target(number)
    if isinstance(target, ResultTarget) or abs(balance) < HALF_ORE:
      continue
    account = _Contribution(number, names.get(number) or f"Konto {number}", balance)
    if on_balance_sheet and isinstance(target, FieldTarget):
      contributions[target.code].append(account)
    elif not on_balance_sheet and isinstance(target, FieldTarget):
      by_field.append((account, target.code))
    elif not on_balance_sheet and isinstance(target, NetTarget):
      by_net[target].append(account)
    else:
      unmapped.append(f"{number} ({account.account_name})")
  if unmapped:
    warnings.append(
      f"Konton utan ruta på INK3R enligt BAS kopplingstabell: {', '.join(unmapped)}. Saldona finns inte med i underlaget; flytta dem till "
      + "ett konto med ruta eller ange rutans belopp själv."
    )

  # Books: the balance sheet and the bookkeeping column.
  books = _Boxes()
  for code, accounts in _balance_contributions(sheet_balances, contributions, warnings).items():
    sign = 1 if code in layout.asset_codes else -1
    for account in accounts:
      books.add(code, account, sign * account.balance, None)

  taxable = _Boxes()
  waiting: dict[str, Ink3NeedsInputReason] = {}
  classifiable: list[Ink3ClassifiableAccount] = []

  def ruta_of(code: str) -> str:
    field = table.by_code.get(code)
    return (field.ruta if field else None) or code

  def classify(account: _Contribution, ruta: str, amount: Decimal, *twins: str | None) -> None:
    """Lists the account for classification. A shared or unclassified one leaves its taxable boxes waiting for the user's figure;
    unclassified wins, since it is the one to fix first."""
    treatment = treatments.get(account.account_number)
    classifiable.append(
      {
        "accountNumber": account.account_number,
        "accountName": account.account_name,
        "ruta": ruta,
        "amount": whole_kronor(amount),
        "treatment": treatment,
      }
    )
    for twin in twins:
      if twin and treatment is None:
        waiting[twin] = "unclassified_account"
      elif twin and treatment == "shared":
        waiting.setdefault(twin, "shared_account")

  for account, code in by_field:
    # A cost is positive in its minus box, an income in its plus box.
    amount = account.balance if layout.income_statement.get(code) == -1 else -account.balance
    twin = layout.taxable_twin.get(code)
    treatment = treatments.get(account.account_number) if twin else None
    books.add(code, account, amount, treatment)
    if twin:
      classify(account, ruta_of(code), amount, twin)
      if treatment == "taxable":
        taxable.add(twin, account, amount, treatment)

  for pair, members in by_net.items():
    plus_twin, minus_twin = layout.taxable_twin.get(pair.plus_code), layout.taxable_twin.get(pair.minus_code)
    to_plus = sum_ore(-m.balance for m in members) >= 0
    # One ruta when both boxes sit on the same row.
    ruta = "/".join(dict.fromkeys((ruta_of(pair.plus_code), ruta_of(pair.minus_code))))
    for member in members:
      treatment = treatments.get(member.account_number)
      books.add(pair.plus_code if to_plus else pair.minus_code, member, -member.balance if to_plus else member.balance, treatment)
      classify(member, ruta, -member.balance, plus_twin, minus_twin)
    taxed = [m for m in members if treatments.get(m.account_number) == "taxable"]
    tax_to_plus = sum_ore(-m.balance for m in taxed) >= 0
    twin = plus_twin if tax_to_plus else minus_twin
    if twin:
      for member in taxed:
        taxable.add(twin, member, -member.balance if tax_to_plus else member.balance, "taxable")

  # Fields, in Skatteverket's order.
  overrides = inputs["fieldOverrides"]
  unknown = [code for code in js_key_order(overrides) if code not in table.by_code or code in INK3_DERIVED_CODES]
  if unknown:
    warnings.append(f"Sparade värden för fältkod {', '.join(unknown)} används inte: koden finns inte för {table.beskattningsperiod} eller är en summa.")
  schablon = _schablonintakt(given.closing_year, given.fonder, warnings)

  taxable_twins = {twin for twin in layout.taxable_twin.values() if twin}
  book_codes = {*layout.asset_codes, *layout.equity_liability_codes, *layout.income_statement}
  fields: dict[str, Ink3Field] = {}
  for definition in table.fields:
    code = definition.code
    derived = code in INK3_DERIVED_CODES
    override = None if derived else overrides.get(code)
    computed: int | None = None
    source: Ink3FieldSource = "input"
    lines: list[Ink3AccountLine] = []
    reason: Ink3NeedsInputReason | None = None
    if code in book_codes:
      computed, lines, source = books.value(code), books.lines[code], "books"
    elif code in taxable_twins:
      computed, lines, source, reason = taxable.value(code), taxable.lines[code], "books", waiting.get(code)
    elif code == INK3S_PFOND_SCHABLON:
      computed, source, reason = schablon, "computed", "not_computable" if schablon is None else None
    elif derived:
      # Filled below, once the parts are known.
      computed, source = 0, "computed"
    if override is not None:
      reason = None
      source = "input" if source == "input" else "override"
    fields[code] = {
      "code": code,
      "blankett": definition.blankett,
      "ruta": definition.ruta,
      "label": definition.label,
      "column": definition.column,
      "sign": definition.sign,
      "datatyp": definition.datatyp,
      "value": computed if override is None else override,
      "computed": computed,
      "source": source,
      "overridable": not derived,
      "needsInput": reason is not None,
      "needsInputReason": reason,
      "accounts": lines,
    }

  def value_of(code: str | None) -> Any:
    value = fields[code]["value"] if code in fields else None
    return value if _is_amount(value) else 0

  def set_result(codes: ResultCodes, result: Any) -> None:
    for code, amount in zip(codes, (max(result, 0), max(-result, 0)), strict=True):
      if code in fields:
        fields[code]["value"] = fields[code]["computed"] = amount

  # 6.20: årets resultat enligt bokföringen, from the final bookkeeping boxes.
  bookkeeping_result = sum(factor * value_of(code) for code, factor in layout.income_statement.items())
  set_result(INK3R_BOOKKEEPING_RESULT, bookkeeping_result)
  # 6.21: the taxable column's result, carried to 7.1/7.2.
  taxable_result = sum(factor * value_of(layout.taxable_twin[code]) for code, factor in layout.income_statement.items())
  set_result(INK3R_TAXABLE_RESULT, taxable_result)
  set_result(INK3S_CARRIED_RESULT, taxable_result)
  # 7.9/7.10: rows 7.1-7.8 by their printed sign.
  taxable_surplus = sum(factor * value_of(code) for code, factor in layout.surplus_terms.items())
  set_result(INK3S_SURPLUS, taxable_surplus)

  # Checks. The balance and årets resultat are held to the result the books give, before any override.
  total_assets = sum(value_of(code) for code in layout.asset_codes)
  total_equity_liabilities = sum(value_of(code) for code in layout.equity_liability_codes)
  books_result = sum(factor * books.value(code) for code, factor in layout.income_statement.items())
  unclosed_result = _result_on_result_accounts(given.closed_rows)
  # Compared in doubles, as Accounted does.
  result_transferred = abs(to_double(_result_on_result_accounts(given.pre_closing_rows)) - to_double(unclosed_result)) >= 0.01
  closed_into_equity = abs(unclosed_result) <= _ROUNDING_TOLERANCE_KR and (result_transferred or given.has_linked_closing_entry)
  adjusted = total_equity_liabilities + (whole_kronor(unclosed_result) if result_transferred else books_result)

  if not given.is_closed:
    warnings.append("Räkenskapsåret är inte stängt; underlaget kan tas fram, men siffrorna kan ändras om fler bokföringar görs.")
  if all(abs(closing_net_debit(row)) < HALF_ORE for row in (*given.closed_rows, *given.pre_closing_rows)):
    warnings.append("Inga bokförda transaktioner hittades för perioden.")
  balance_diff = abs(total_assets - adjusted)
  if balance_diff > _ROUNDING_TOLERANCE_KR and (total_assets > 0 or adjusted > 0):
    warnings.append(f"Balansräkningen är inte i balans. Tillgångar: {total_assets} kr, Eget kapital och skulder: {adjusted} kr (differens: {balance_diff} kr).")
  if closed_into_equity:
    booked = whole_kronor(-sheet_balances.get(given.closing_account or "", _ZERO))
    if abs(booked - books_result) > _ROUNDING_TOLERANCE_KR:
      warnings.append(
        f"Årets resultat enligt resultaträkningen ({books_result} kr) stämmer inte med det bokförda resultatet på konto "
        + f"{given.closing_account} ({booked} kr)."
      )
  for field in fields.values():
    if field["datatyp"] == "Numeriskt_B" and value_of(field["code"]) < 0:
      warnings.append(
        f"Ruta {field['ruta'] or field['code']} (fältkod {field['code']}) blir {field['value']} kr, men rutan tar bara belopp från 0. "
        + "Kontrollera kontona bakom rutan."
      )
  for a, b in INK3_EXCLUSIVE_PAIRS:
    if all(code in fields and fields[code]["value"] is True for code in (a, b)):
      warnings.append(f"Fältkod {a} och {b} kan inte båda vara ikryssade.")

  suf_applicable = inputs["allmannyttig"] is True
  waiting_count = sum(field["needsInput"] for field in fields.values())
  if waiting_count:
    warnings.append(
      f"{waiting_count} {'ruta behöver' if waiting_count == 1 else 'rutor behöver'} din bedömning: konton som är delade eller inte klassade, "
      + "eller ett belopp som inte kan räknas fram."
    )
  if inputs["allmannyttig"] is None:
    warnings.append("Ange om föreningen är allmännyttig. Bedömningen är föreningens egen; den avgör om INK3SUF ska lämnas.")

  filing: dict[str, Any] = {}
  for code, field in fields.items():
    value = field["value"]
    if field["blankett"] == "INK3SUF" and not suf_applicable:
      continue
    if value is True:
      filing[code] = "X"
    elif (isinstance(value, str) and js_trim(value)) or value_of(code):
      filing[code] = value

  return {
    "fields": list(fields.values()),
    "filing": filing,
    "accounts": sorted(classifiable, key=lambda account: account["accountNumber"]),
    "totals": {
      "totalAssets": total_assets,
      "totalEquityLiabilities": adjusted,
      "bookkeepingResult": bookkeeping_result,
      "taxableResult": taxable_result,
      "taxableSurplus": taxable_surplus,
    },
    "complete": inputs["allmannyttig"] is not None and not waiting_count,
    "sufApplicable": suf_applicable,
    "warnings": warnings,
  }


async def generate_ink3_underlag(session: AsyncSession, company_id: UUID | str, fiscal_period_id: UUID | str) -> Ink3Underlag:
  """generateInk3Underlag: the INK3 underlag for a räkenskapsår of an ideell förening."""
  repository = ReportRepository(session)
  period = await repository.fiscal_period(company_id, str(fiscal_period_id))
  if period is None:
    raise LookupError("Fiscal period not found")
  settings = await repository.company_settings(company_id) or {}
  entity_type = await resolve_company_entity_type(session, company_id, settings.get("entity_type"))
  if files_income_return(entity_type) != "INK3":
    raise Ink3WrongLegalFormError
  start, end = period["period_start"], period["period_end"]
  table = resolve_ink3_field_table(end)

  inputs = await load_ink3_inputs(session, company_id, fiscal_period_id)
  closed = await trial_balance.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  pre_closing = await trial_balance.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="exclude-final")
  fonder = await closing.list_existing_periodiseringsfonder(session, company_id, end, start, period["opening_balance_entry_id"])

  result = compute_ink3_underlag(
    Ink3EngineInput(
      table=table,
      inputs=inputs,
      closed_rows=closed["rows"],
      pre_closing_rows=pre_closing["rows"],
      closing_account=result_closing_accounts(entity_type)["closing"],
      fonder=fonder,
      closing_year=int(end[:4]),
      is_closed=bool(period["is_closed"]),
      has_linked_closing_entry=bool(period["closing_entry_id"]),
    )
  )
  return {
    "fiscalYear": {"id": period["id"], "name": period["name"], "start": start, "end": end, "isClosed": bool(period["is_closed"])},
    "beskattningsperiod": ink3_beskattningsperiod(end),
    "fieldTable": {"beskattningsperiod": table.beskattningsperiod, "files": [file["file"] for file in table.source["files"]]},
    "companyInfo": {"companyName": settings.get("company_name") or "Okänt företag", "orgNumber": settings.get("org_number") or None},
    "allmannyttig": inputs["allmannyttig"],
    **result,
  }
