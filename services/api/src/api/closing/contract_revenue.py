"""Pågående arbeten (K3 kapitel 23): the company's uppdrag, its choice of method and adjustment account, and the year's booking
(src/lib/bokslut/pagaende-arbeten/register.ts, schemas.ts and types.ts): the change in the positions on balansdagen through
contract_revenue_posting. Behind FORTKNOX_CONTRACT_REVENUE_ENABLED.

The adjustment account stays outside the momsdeklaration: the rutor are derived from the account, so it is pinned with no
momskod, no momsruta and momssats 0 (ingen moms), which no ruta reads. The database keeps it there: saving the settings pins it
first, and an account a booked year took the adjustment on stays pinned after the settings move or are deleted.

Pågående arbeten are booked here under K3 kapitel 23, so only in a year reported under K3 (the year's own framework).
"""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_code, pg_error_message
from api.bookkeeping.service import ContractRevenueRefusal, ContractRevenueRefusedError
from api.closing import contract_revenue_posting as posting
from api.closing import contract_revenue_repository as repository
from api.closing.contract_revenue_calculator import ContractInput, ContractRevenueAccounts, ContractRevenueResult, compute_contract_revenue
from api.closing.contract_revenue_methods import ContractRevenueMethod
from api.closing.repository import fiscal_period_or_raise
from api.closing.rows import uuid_or_none
from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema
from api.common.zod import RefineCtx, ZBool, ZMoney, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, refine, trim, uuid, zod_output, zod_refine
from api.companies.accounting_framework import AccountingFramework, resolve_accounting_framework
from api.reports import vat_revenue_accounts

type _Amount = Annotated[ZMoney, gte(0), lte(1_000_000_000)]


class ContractRevenueSettingsSchema(ZodModel):
  """The company's method and adjustment account (contract_revenue_settings)."""

  method: Literal["successiv", "fardigstallande"]
  revenue_account: Annotated[
    AccountNumberSchema, refine(lambda a: re.fullmatch(r"3[0-7][0-9][0-9]", a) is not None, "Välj ett intäktskonto i nettoomsättningen (30-37)")
  ]


class ContractSchema(ZodModel):
  """A pågående uppdrag with its figures on a balansdag (contract_revenue_contracts)."""

  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  kind: Literal["fast_pris", "lopande_rakning"]
  figures_as_of: IsoDateSchema
  contract_value: _Amount
  expected_total_cost: _Amount
  costs_to_date: _Amount = 0  # type: ignore[assignment]
  billed_to_date: _Amount = 0  # type: ignore[assignment]
  retained_amounts: _Amount = 0  # type: ignore[assignment]
  reliable_outcome: ZBool = True
  grade_method: Literal["utgifter", "undersokning", "fysisk"] = "utgifter"
  stated_grade: Annotated[ZNumber, gte(0), lte(1)] | None = None
  reimbursable_costs: _Amount | None = None
  value_worked: _Amount | None = None
  substantially_complete: ZBool = False

  @zod_refine
  def _states_its_grade(self) -> "ContractSchema":
    ctx = RefineCtx()
    if self.grade_method != "utgifter" and self.stated_grade is None:
      ctx.add("Ange färdigställandegraden", ["stated_grade"])
    ctx.done()
    return self


# Keys whose zod default is null: the parse output holds them even when the caller left them out.
_CONTRACT_NULLS = ("stated_grade", "reimbursable_costs", "value_worked")


def contract_input(body: ContractSchema) -> dict[str, Any]:
  """The parsed ContractSchema as the register takes it: every key, the ones defaulting to null included."""
  return {**dict.fromkeys(_CONTRACT_NULLS), **zod_output(body)}


class BookContractRevenueSchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()]


class ContractRevenueError(Exception):
  """A refusal with its structured-error code (CONTRACT_REVENUE_*)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


# What the database's refusals of a booking answer (commit_contract_revenue).
_REFUSAL_CODES: dict[ContractRevenueRefusal, str] = {
  "not_k3": "CONTRACT_REVENUE_NOT_K3",
  "stale": "CONTRACT_REVENUE_STALE",
  "later_year": "CONTRACT_REVENUE_LATER_YEAR_BOOKED",
}


def contract_from_row(row: Mapping[str, Any]) -> ContractInput:
  return ContractInput(
    id=row["id"],
    name=row["name"],
    kind=row["kind"],
    uppdragsinkomst=row["contract_value"],
    beraknade_totala_utgifter=row["expected_total_cost"],
    nedlagda_utgifter=row["costs_to_date"],
    fakturerat=row["billed_to_date"],
    innehallna_belopp=row["retained_amounts"],
    tillforlitligt_utfall=row["reliable_outcome"],
    fardigstallandegrad_metod=row["grade_method"],
    angiven_fardigstallandegrad=row["stated_grade"],
    ersattningsbara_utgifter=row["reimbursable_costs"],
    upparbetat_lopande=row["value_worked"],
    vasentligen_fullgjort=row["substantially_complete"],
  )


async def get_contract_revenue_settings(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  """{method, revenue_account}, None before they are chosen."""
  return await repository.settings(session, company_id)


async def save_contract_revenue_settings(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Chooses the method and the adjustment account. The account must be a class 3 account of the chart that no ruta reads today
  and that carries no posted line outside the register's own verifikat; it is then pinned at momssats 0 (ingen moms). An account
  with a momskod, a momsruta or a momssats is refused rather than cleared: that configuration is the company's, and a sales
  account must not become the adjustment account."""
  account = input_["revenue_account"]
  row = await repository.chart_account(session, company_id, account)
  if row is None:
    raise ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_MISSING", {"account": account})
  if _read_by_ruta(row):
    raise ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_VAT", {"account": account})

  # In use for something else: asked before the momssats is pinned, so a refused account keeps its configuration. The settings
  # trigger holds the same rule.
  if await repository.account_in_use(session, company_id, account):
    chosen = await repository.settings(session, company_id)
    if chosen is None or chosen["revenue_account"] != account:
      raise ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_IN_USE", {"account": account})

  try:
    async with session.begin_nested():
      if row["default_vat_rate"] is None:
        await repository.pin_outside_vat(session, company_id, account)
      return await repository.save_settings(session, company_id, user_id, method=input_["method"], revenue_account=account)
  except DBAPIError as error:
    if pg_error_code(error) == "PT409" and pg_error_message(error) == "CONTRACT_REVENUE_ACCOUNT_IN_USE":
      raise ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_IN_USE", {"account": account}) from error
    raise


def _read_by_ruta(row: Mapping[str, Any]) -> bool:
  """resolve_revenue_declaration_box covers the fixed BAS map and the inference; a momskod, a momsruta or a momssats other than 0
  is refused as it stands."""
  return (
    row["account_number"] in vat_revenue_accounts.RUTA_05_EXCLUDED_ACCOUNTS
    or row["default_vat_treatment"] is not None
    or row["vat_box"] is not None
    or bool(row["default_vat_rate"])
    or vat_revenue_accounts.resolve_revenue_declaration_box(row) is not None
  )


async def delete_contract_revenue_settings(session: AsyncSession, company_id: UUID) -> None:
  """Stops using pågående arbeten: the method and account are removed. The uppdrag stay, and so does the pin on an account a
  booked year took the adjustment on; any other account is released."""
  if not await repository.delete_settings(session, company_id):
    raise ContractRevenueError("CONTRACT_REVENUE_NOT_CONFIGURED")


async def list_contracts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The uppdrag, oldest first, amounts as Decimal."""
  return await repository.contracts(session, company_id)


async def create_contract(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  return await repository.insert_contract(session, company_id, user_id, input_)


async def update_contract(session: AsyncSession, company_id: UUID, contract_id: str, input_: Mapping[str, Any]) -> dict[str, Any]:
  id_ = uuid_or_none(contract_id)
  row = await repository.update_contract(session, company_id, id_, input_) if id_ else None
  if row is None:
    raise ContractRevenueError("CONTRACT_REVENUE_NOT_FOUND")
  return row


async def delete_contract(session: AsyncSession, company_id: UUID, contract_id: str) -> None:
  id_ = uuid_or_none(contract_id)
  if id_ is None or not await repository.delete_contract(session, company_id, id_):
    raise ContractRevenueError("CONTRACT_REVENUE_NOT_FOUND")


@dataclass(frozen=True, slots=True)
class _Year:
  method: ContractRevenueMethod
  accounts: ContractRevenueAccounts
  balansdag: str
  framework: AccountingFramework
  rows: list[dict[str, Any]]

  @property
  def contracts(self) -> list[ContractInput]:
    return [contract_from_row(row) for row in self.rows]

  @property
  def stated_on_other_day(self) -> list[str]:
    """The uppdrag whose figures are stated for another day than balansdagen."""
    return [row["name"] for row in self.rows if row["figures_as_of"] != self.balansdag]

  def named_issues(self, result: ContractRevenueResult) -> list[dict[str, str]]:
    names = {row["id"]: row["name"] for row in self.rows}
    return [{"code": issue.code, "contract": names.get(issue.contract_id, issue.contract_id)} for issue in result.issues]


async def _load_year(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> _Year:
  settings = await repository.settings(session, company_id)
  if settings is None:
    raise ContractRevenueError("CONTRACT_REVENUE_NOT_CONFIGURED")
  id_ = uuid_or_none(fiscal_period_id)
  period = await fiscal_period_or_raise(session, company_id, id_) if id_ else None
  if period is None:
    raise ContractRevenueError("CONTRACT_REVENUE_NO_PERIOD")
  return _Year(
    method=settings["method"],
    accounts=ContractRevenueAccounts(revenue_adjustment=settings["revenue_account"]),
    balansdag=period.period_end,
    framework=await resolve_accounting_framework(session, company_id, fiscal_period_id),
    rows=await repository.contracts(session, company_id),
  )


async def preview_contract_revenue_year(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """ContractRevenueYearPreview, what booking the year would do, without booking it. `framework` is the year's: it is booked only
  under K3. `stated_on_other_day` names the uppdrag whose figures are for another day than balansdagen, `unregistered` is what the
  position accounts hold beyond the register's own verifikat, which the booking leaves as it is."""
  year = await _load_year(session, company_id, fiscal_period_id)
  register = await posting.fetch_register_balances(session, company_id, year.balansdag)
  ledger = await posting.fetch_ledger_position_balances(session, company_id, fiscal_period_id, year.accounts)
  result = compute_contract_revenue(year.method, year.contracts, year.accounts, register)
  return {
    "method": year.method,
    "balansdag": year.balansdag,
    "framework": year.framework,
    "revenue_account": year.accounts.revenue_adjustment,
    "positions": [asdict(position) for position in result.positions],
    "lines": result.lines,
    "issues": year.named_issues(result),
    "stated_on_other_day": year.stated_on_other_day,
    "unregistered": posting.unregistered_balances(ledger, register, year.accounts),
  }


async def book_contract_revenue_year(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """Books the year's change in the pågående arbeten on balansdagen: `{result, entry}`, the entry None when nothing changed. The
  year must be reported under K3 (kapitel 23 is the rule booked here; K2 has its own in kapitel 6), every uppdrag's figures must be
  stated for that balansdag (a figure for another day would book the wrong year), and the calculation must have no open issue (a
  missing grade or value, an estimate below the costs already incurred). Booking the same year again books only what changed; a
  second booking computed from the same state (a double click), or an earlier year while a later year's booking stands, is refused
  by the database."""
  year = await _load_year(session, company_id, fiscal_period_id)
  if year.framework != "k3":
    raise ContractRevenueError("CONTRACT_REVENUE_NOT_K3", {"framework": year.framework})
  if other_day := year.stated_on_other_day:
    raise ContractRevenueError("CONTRACT_REVENUE_FIGURES_DATE", {"balansdag": year.balansdag, "contracts": other_day})
  try:
    result, entry = await posting.book_contract_revenue_adjustment(
      session,
      company_id,
      user_id,
      fiscal_period_id=fiscal_period_id,
      period_end=year.balansdag,
      method=year.method,
      contracts=year.contracts,
      accounts=year.accounts,
      refuse_with_issues=True,
    )
  except posting.ContractRevenueAccountError as error:
    # The database keeps the account outside every ruta; this is the last check before the verifikat.
    raise ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_VAT", {"account": error.account}) from error
  except ContractRevenueRefusedError as error:
    raise ContractRevenueError(_REFUSAL_CODES[error.reason]) from error
  if result.issues:
    raise ContractRevenueError("CONTRACT_REVENUE_INCOMPLETE", {"issues": year.named_issues(result)})
  return {"result": result, "entry": entry}
