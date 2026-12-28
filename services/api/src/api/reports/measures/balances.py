"""The balance measures (as_of), read off the balance sheet's trial balance: kundfordringar, leverantörsskulder, banksaldo and
likvida medel (port of the balance half of src/lib/measures/definitions.ts)."""

# ruff: noqa: E501 - the definitions and sentences are kept on one line, verbatim from the TS

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.account_roles import AccountRole, AccountRoleError, AccountRoleScope, resolve_account_role
from api.cash_accounts.invoice_payee import is_bank_cash_account
from api.common.db_error import db_error
from api.money import round_ore
from api.reports.data_status import build_report_data_status
from api.reports.kpi import calculate_cash_position, cash_position_rows, fetch_kpi_account_overrides
from api.reports.measures.explain import AccountLedger, flatten_lines, ledger_for_accounts, printed, ties_out
from api.reports.measures.params import require_fiscal_period_containing
from api.reports.measures.types import (
  AsOfScope,
  MeasureBreakdown,
  MeasureCaveat,
  MeasureComputation,
  MeasureComputed,
  MeasureContext,
  MeasureContributor,
  MeasureDefinition,
  MeasureFiscalPeriod,
  MeasureId,
  MeasureRefusal,
)
from api.reports.trial_balance import generate_trial_balance

_ZERO = Decimal(0)

type Side = Literal["debit", "credit"]
"""An account's normal side: debit minus credit for an asset, the reverse for a liability."""


class BankAccount(NamedTuple):
  account: str
  cash_account_id: str | None
  role: AccountRole | None


class BalanceSource[Accounts](NamedTuple):
  """The balance sheet's trial balance at a date (every posted entry up to it, resultatavslut included), and which of its
  accounts the measure reads."""

  fiscal_period: MeasureFiscalPeriod
  rows: Sequence[Mapping[str, Any]]
  accounts: Accounts


async def _jurisdiction_of(session: AsyncSession, company_id: UUID | str) -> AccountRoleScope:
  """companies.jurisdiction, the only per-company input the account-role resolver takes."""
  try:
    found = await session.execute(text("SELECT jurisdiction FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})
  except DBAPIError as error:
    raise db_error(error, "company jurisdiction read failed") from error
  return AccountRoleScope(found.scalar_one_or_none() or "")


async def _role_account(ctx: MeasureContext, role: AccountRole, name_sv: str) -> str:
  """The account a role resolves to for the company, or a refusal: never a Swedish default for another country."""
  try:
    return resolve_account_role(await _jurisdiction_of(ctx.session, ctx.company_id), role)
  except AccountRoleError as error:
    country = error.jurisdiction or "okänt"
    raise MeasureRefusal(
      "MEASURE_ACCOUNT_ROLE_UNAVAILABLE",
      f"{name_sv} kan inte beräknas: bolagets land ({country}) har inget konto för rollen {role}. Inget värde har räknats fram.",
      {"role": role, "jurisdiction": error.jurisdiction, "reason": error.code},
    ) from error


def _on_side(row: Mapping[str, Any] | None, column: Literal["opening", "closing"], side: Side) -> Decimal:
  if row is None:
    return _ZERO
  net = row[f"{column}_debit"] - row[f"{column}_credit"]
  return round_ore(net if side == "debit" else -net)


def _account_contributor(account: str, row: Mapping[str, Any] | None, side: Side) -> MeasureContributor:
  return {
    "kind": "account",
    "account_number": account,
    "name": account if row is None else row["account_name"],
    "amount": _on_side(row, "closing", side),
    "opening_balance": _on_side(row, "opening", side),
  }


async def _computed[Accounts](
  ctx: MeasureContext, as_of: str, value: Decimal, source: BalanceSource[Accounts], caveats: list[MeasureCaveat]
) -> MeasureComputed[BalanceSource[Accounts]]:
  fiscal_period = source.fiscal_period
  result: MeasureComputation = {
    "value": value,
    "count": None,
    "as_of": as_of,
    "period": {"start": fiscal_period["period_start"], "end": as_of, "fiscal_period_id": fiscal_period["id"]},
    "caveats": caveats,
    # The trust signals over the fiscal year up to the date.
    "data_status": await build_report_data_status(ctx.session, ctx.company_id, period_id=fiscal_period["id"], to_date=as_of),
  }
  return MeasureComputed(result, source)


async def _balance_at(ctx: MeasureContext, as_of: str) -> tuple[MeasureFiscalPeriod, Sequence[Mapping[str, Any]]]:
  """The same trial balance the balance sheet makes for /reports/balance-sheet?as_of=."""
  fiscal_period = await require_fiscal_period_containing(ctx, as_of)
  balance = await generate_trial_balance(ctx.session, ctx.company_id, fiscal_period["id"], closing_entry="include", to_date=as_of)
  return fiscal_period, balance["rows"]


def _tie_out(value: Decimal, contributors: list[MeasureContributor], ledgers: Mapping[str, AccountLedger], side: Side) -> MeasureBreakdown:
  """Each account's huvudbok (opening plus lines up to the date) equals its contributor, and the contributors add up to
  the value."""
  problems = []
  for contributor in contributors:
    number, amount = contributor["account_number"], contributor["amount"]
    ledger = ledgers.get(number)
    closing = _ZERO if ledger is None else ledger.closing if side == "debit" else -ledger.closing
    if not ties_out(closing, amount, (len(ledger.lines) if ledger else 0) + 1):
      problems.append(f"account {number}: huvudbok {printed(round_ore(closing))} vs balance {printed(amount)}")
  total = sum((c["amount"] for c in contributors), _ZERO)
  if not ties_out(total, value, len(contributors)):
    problems.append(f"contributors sum {printed(round_ore(total))} vs value {printed(value)}")
  return MeasureBreakdown(contributors, {"kind": "journal_lines", "items": flatten_lines(ledgers.values())}, problems)


async def _explained(
  ctx: MeasureContext, scope: AsOfScope, computed: MeasureComputed[BalanceSource[Any]], contributors: Iterable[MeasureContributor], side: Side = "debit"
) -> MeasureBreakdown:
  listed = list(contributors)
  accounts = [c["account_number"] for c in listed]
  ledgers = await ledger_for_accounts(ctx, computed.source.fiscal_period["id"], accounts, to_date=scope.as_of)
  return _tie_out(computed.result["value"], listed, ledgers, side)


def _role_balance_measure(
  id_: MeasureId, role: AccountRole, side: Side, *, name_sv: str, name_en: str, definition: str, definition_sv: str
) -> MeasureDefinition[AsOfScope, BalanceSource[str]]:
  """A balance measure on one account role."""

  async def compute(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[BalanceSource[str]]:
    account = await _role_account(ctx, role, name_sv)
    source = BalanceSource(*await _balance_at(ctx, scope.as_of), account)
    return await _computed(ctx, scope.as_of, _on_side(_row_of(source.rows, account), "closing", side), source, [])

  async def explain(ctx: MeasureContext, scope: AsOfScope, computed: MeasureComputed[BalanceSource[str]]) -> MeasureBreakdown:
    account = computed.source.accounts
    contributor = _account_contributor(account, _row_of(computed.source.rows, account), side)
    return await _explained(ctx, scope, computed, [{**contributor, "role": role}], side)

  return MeasureDefinition(
    id=id_,
    name_sv=name_sv,
    name_en=name_en,
    definition=definition,
    definition_sv=definition_sv,
    dimension="as_of",
    equals={
      "report": "Balansräkning",
      "figure": f"the row of the {role} role account (asset_sections / equity_liability_sections), as_of = the measure's as_of",
      "v1_path": "/reports/balance-sheet",
      "mcp_tool": "gnubok_get_balance_sheet",
    },
    compute=compute,
    explain=explain,
  )


def _row_of(rows: Iterable[Mapping[str, Any]], account: str) -> Mapping[str, Any] | None:
  return next((row for row in rows if row["account_number"] == account), None)


ACCOUNTS_RECEIVABLE = _role_balance_measure(
  "accounts_receivable",
  "accounts_receivable",
  "debit",
  name_sv="Kundfordringar",
  name_en="Accounts receivable",
  definition="Booked balance (debit minus credit) of the receivables control account at the end of as_of_date: the account the accounts_receivable role resolves to for the company's jurisdiction (BAS 1510 in the Swedish pack), every posted entry up to the date, opening balance included. The ledger figure, not the invoice register: open customer invoices are unpaid_customer_invoices, and a difference between the two is what the receivables reconciliation investigates.",
  definition_sv="Bokfört saldo (debet minus kredit) på kundfordringskontot vid dagens slut för as_of_date: kontot för rollen accounts_receivable (BAS 1510 i den svenska kontoplanen), alla bokförda verifikat till och med datumet, ingående balans inräknad. Bokföringens siffra, inte fakturaregistrets: obetalda kundfakturor är måttet unpaid_customer_invoices.",
)

ACCOUNTS_PAYABLE = _role_balance_measure(
  "accounts_payable",
  "accounts_payable",
  "credit",
  name_sv="Leverantörsskulder",
  name_en="Accounts payable",
  definition="Booked balance (credit minus debit) of the payables control account at the end of as_of_date: the account the accounts_payable role resolves to for the company's jurisdiction (BAS 2440 in the Swedish pack), every posted entry up to the date, opening balance included. The ledger figure, not the supplier invoice register: open supplier invoices are unpaid_supplier_invoices.",
  definition_sv="Bokfört saldo (kredit minus debet) på leverantörsskuldkontot vid dagens slut för as_of_date: kontot för rollen accounts_payable (BAS 2440 i den svenska kontoplanen), alla bokförda verifikat till och med datumet, ingående balans inräknad. Bokföringens siffra, inte leverantörsfakturaregistrets: obetalda leverantörsfakturor är måttet unpaid_supplier_invoices.",
)


async def _bank_accounts(ctx: MeasureContext, role_bank: str) -> tuple[list[BankAccount], bool]:
  """The bank accounts of the cash account register and the bank role's account, by number, and whether the register holds any."""
  try:
    register = await ctx.session.execute(
      text("SELECT id::text AS id, ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid) ORDER BY ledger_account"),
      {"c": str(ctx.company_id)},
    )
  except DBAPIError as error:
    raise db_error(error, "cash accounts read failed") from error
  registered: dict[str, str] = {}
  for row in register.mappings():
    if is_bank_cash_account(row):
      registered.setdefault(row["ledger_account"], row["id"])
  numbers = sorted({*registered, role_bank})
  return [BankAccount(number, registered.get(number), "bank" if number == role_bank else None) for number in numbers], bool(registered)


async def _bank_balance(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[BalanceSource[list[BankAccount]]]:
  role_bank = await _role_account(ctx, "bank", _BANK_BALANCE_NAME)
  accounts, registered = await _bank_accounts(ctx, role_bank)
  source = BalanceSource(*await _balance_at(ctx, scope.as_of), accounts)
  value = round_ore(sum((_on_side(_row_of(source.rows, a.account), "closing", "debit") for a in accounts), _ZERO))
  empty: MeasureCaveat = {
    "code": "BANK_REGISTER_EMPTY",
    "message_sv": f"Bolaget har inga bankkonton i kontoregistret. Banksaldot avser kontot för rollen bank ({role_bank}); bankkonton på andra konton ingår inte.",
    "message_en": f"The company has no bank accounts in its cash account register. The balance is the bank role account ({role_bank}) only; bank accounts booked on other accounts are not included.",
  }
  return await _computed(ctx, scope.as_of, value, source, [] if registered else [empty])


async def _explain_bank_balance(ctx: MeasureContext, scope: AsOfScope, computed: MeasureComputed[BalanceSource[list[BankAccount]]]) -> MeasureBreakdown:
  contributors = []
  for bank in computed.source.accounts:
    contributor = _account_contributor(bank.account, _row_of(computed.source.rows, bank.account), "debit")
    if bank.role is not None:
      contributor["role"] = bank.role
    if bank.cash_account_id is not None:
      contributor["cash_account_id"] = bank.cash_account_id
    contributors.append(contributor)
  return await _explained(ctx, scope, computed, contributors)


_BANK_BALANCE_NAME = "Banksaldo (bokfört)"
BANK_BALANCE = MeasureDefinition(
  id="bank_balance",
  name_sv=_BANK_BALANCE_NAME,
  name_en="Bank balance (booked)",
  definition="Booked balance (debit minus credit) at the end of as_of_date of each bank account, summed: the giro and bank accounts of the company's cash account register, plus the account the bank role resolves to (BAS 1930 in the Swedish pack). Per account in the explanation. The balance in the books, not the balance the bank reports: bank transactions without a verifikat are not in it (data_status counts them). Kassa (till) and payment-provider clearing accounts are not bank accounts; liquid_funds includes the till.",
  definition_sv="Bokfört saldo (debet minus kredit) vid dagens slut för as_of_date på varje bankkonto, summerat: bolagets bank- och girokonton i kontoregistret plus kontot för rollen bank (BAS 1930 i den svenska kontoplanen). Per konto i förklaringen. Saldot i bokföringen, inte det banken visar: banktransaktioner utan verifikat ingår inte.",
  dimension="as_of",
  equals={
    "report": "Balansräkning",
    "figure": "the sum of the rows of these bank accounts in the group Kassa och bank, as_of = the measure's as_of",
    "v1_path": "/reports/balance-sheet",
    "mcp_tool": "gnubok_get_balance_sheet",
  },
  compute=_bank_balance,
  explain=_explain_bank_balance,
)


async def _liquid_funds(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[BalanceSource[list[str] | None]]:
  fiscal_period, rows = await _balance_at(ctx, scope.as_of)
  try:
    overrides = (await fetch_kpi_account_overrides(ctx.session, ctx.company_id)).get("cashPosition")
  except DBAPIError as error:
    raise db_error(error, "kpi preferences read failed") from error
  caveats: list[MeasureCaveat] = []
  if overrides:
    chosen = ", ".join(overrides)
    caveats.append(
      {
        "code": "KPI_CASH_ACCOUNTS_CHOSEN",
        "message_sv": f"Bolaget har valt egna konton för nyckeltalet Kassa ({chosen}); likvida medel summerar de kontona.",
        "message_en": f'The company chose its own accounts for the KPI "Kassa" ({chosen}); liquid funds sums those accounts.',
      }
    )
  value = calculate_cash_position(rows, overrides)
  return await _computed(ctx, scope.as_of, value, BalanceSource(fiscal_period, rows, overrides), caveats)


async def _explain_liquid_funds(ctx: MeasureContext, scope: AsOfScope, computed: MeasureComputed[BalanceSource[list[str] | None]]) -> MeasureBreakdown:
  rows = cash_position_rows(computed.source.rows, computed.source.accounts)
  return await _explained(ctx, scope, computed, [_account_contributor(row["account_number"], row, "debit") for row in rows])


LIQUID_FUNDS = MeasureDefinition(
  id="liquid_funds",
  name_sv="Likvida medel",
  name_en="Liquid funds",
  definition='Kassa och bank: the closing balance (debit minus credit) at the end of as_of_date of every account in the cash and bank group (BAS 19xx in the Swedish pack), or of the accounts the company chose for the KPI "Kassa" when it overrode them (a caveat says so). Includes the till and every bank account, booked balances only. Equals the cash position of the KPI report (nyckeltal) over the fiscal year up to the date.',
  definition_sv="Kassa och bank: utgående saldo (debet minus kredit) vid dagens slut för as_of_date på alla konton i gruppen kassa och bank (BAS 19xx i den svenska kontoplanen), eller på de konton bolaget valt för nyckeltalet Kassa. Bokförda saldon. Samma siffra som Kassa i nyckeltalsrapporten.",
  dimension="as_of",
  equals={
    "report": "Nyckeltal (KPI-rapporten)",
    "figure": "cash_position (MCP) / cashPosition (v1) for the fiscal year up to as_of",
    "v1_path": "/reports/kpi",
    "mcp_tool": "gnubok_get_kpi_report",
  },
  compute=_liquid_funds,
  explain=_explain_liquid_funds,
)
