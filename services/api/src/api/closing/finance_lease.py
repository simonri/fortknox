"""The lessee's register of finansiella leasingavtal (finance_leases) and the year's booking: the start of each new lease (asset
and liability, K3 20.5) and the year-end adjustment for all of them (20.9, 20.11), once per year (finance_lease_postings)
(src/lib/bokslut/leasing/register.ts and schemas.ts). Opt-in: company_settings.finance_lease_capitalisation, the company's
choice against the 20.29 relief. The arithmetic is in finance_lease_schedule.py.
"""

from collections.abc import Mapping
from dataclasses import fields
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.posting_types import BusinessEventDraft
from api.bookkeeping.year_end_business_events import posting_evidence
from api.closing import finance_lease_repository as repository
from api.closing import settings_repository
from api.closing.finance_lease_posting import LeaseToBook, book_finance_leases_year_end
from api.closing.finance_lease_schedule import FinanceLease, LeaseAccounts, LeaseSchedule, accrued_interest_at, initial_recognition_lines, lease_schedule
from api.closing.repository import fiscal_period_or_raise
from api.common.api_schemas._shared import one_of
from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema
from api.common.zod import (
  RefineCtx,
  ZBool,
  ZInt,
  ZMoney,
  ZNumber,
  ZodModel,
  ZString,
  gt,
  gte,
  lte,
  max_len,
  min_len,
  refine,
  trim,
  uuid,
  zod_output,
  zod_refine,
)

# The accounts a new finansiellt leasingavtal starts from (BAS 2026): 1227 Finansiellt leasade inventarier and its 1229,
# the liability on 2399 (BAS has no lease-liability account of its own), payments booked on 5220 Hyra av inventarier,
# interest on 8419, accrued interest on 2960 and the depreciation on 7836 Avskrivningar på leasade tillgångar. The
# company changes any of them per lease.
FINANCE_LEASE_DEFAULT_ACCOUNTS: dict[str, str] = {
  "asset_account": "1227",
  "accumulated_depreciation_account": "1229",
  "liability_account": "2399",
  "lease_cost_account": "5220",
  "interest_account": "8419",
  "accrued_interest_account": "2960",
  "depreciation_account": "7836",
}

type _Amount = Annotated[ZMoney, gte(0), lte(1_000_000_000)]
type _PositiveAmount = Annotated[ZMoney, gt(0), lte(1_000_000_000)]


class CreateFinanceLeaseSchema(ZodModel):
  """A finansiellt leasingavtal as the register takes it (finance_leases)."""

  name: Annotated[ZString, trim(), min_len(1), max_len(200)]
  start_date: Annotated[IsoDateSchema, refine(lambda d: d.endswith("-01"), "Leasingavtalet ska börja den första i en månad")]
  fair_value: _PositiveAmount
  payment: _PositiveAmount
  number_of_payments: Annotated[ZInt, gte(1), lte(600)]
  periods_per_year: Annotated[int, one_of((1, 2, 4, 12))]
  payments_in_advance: ZBool
  guaranteed_residual: _Amount = 0  # type: ignore[assignment]
  annual_rate_percent: Annotated[ZNumber, gte(0), lte(99)]
  direct_costs: _Amount = 0  # type: ignore[assignment]
  useful_life_months: Annotated[ZInt, gte(1), lte(1200)]
  ownership_transfers: ZBool = False
  asset_account: AccountNumberSchema
  accumulated_depreciation_account: AccountNumberSchema
  liability_account: AccountNumberSchema
  lease_cost_account: AccountNumberSchema
  interest_account: AccountNumberSchema = FINANCE_LEASE_DEFAULT_ACCOUNTS["interest_account"]
  accrued_interest_account: AccountNumberSchema = FINANCE_LEASE_DEFAULT_ACCOUNTS["accrued_interest_account"]
  depreciation_account: AccountNumberSchema = FINANCE_LEASE_DEFAULT_ACCOUNTS["depreciation_account"]
  direct_cost_account: AccountNumberSchema | None = None

  @zod_refine
  def _direct_costs_have_an_account(self) -> "CreateFinanceLeaseSchema":
    ctx = RefineCtx()
    if self.direct_costs != 0 and self.direct_cost_account is None:
      ctx.add("Ange kontot för de direkta utgifterna", ["direct_cost_account"])
    ctx.done()
    return self


def finance_lease_input(body: CreateFinanceLeaseSchema) -> dict[str, Any]:
  """The parsed CreateFinanceLeaseSchema as the register takes it: every key, direct_cost_account's null default included."""
  return {"direct_cost_account": None, **zod_output(body)}


class BookFinanceLeaseYearSchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()]


class FinanceLeaseError(Exception):
  """A refusal with its structured-error code (FINANCE_LEASE_*)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


def lease_from_row(row: Mapping[str, Any]) -> FinanceLease:
  return FinanceLease(**{term.name: row[term.name] for term in fields(FinanceLease)})


def accounts_from_row(row: Mapping[str, Any]) -> LeaseAccounts:
  return LeaseAccounts(**{account.name: row[f"{account.name}_account"] for account in fields(LeaseAccounts)})


async def list_finance_leases(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """The register's rows by their start, amounts as Decimal."""
  return await repository.finance_leases(session, company_id)


async def get_finance_lease(session: AsyncSession, company_id: UUID, lease_id: str) -> tuple[dict[str, Any], LeaseSchedule]:
  """The row and its schedule; FinanceLeaseError FINANCE_LEASE_NOT_FOUND for an unknown or malformed id."""
  id_ = _uuid_or_none(lease_id)
  row = await repository.finance_lease(session, company_id, id_) if id_ else None
  if row is None:
    raise FinanceLeaseError("FINANCE_LEASE_NOT_FOUND")
  return row, lease_schedule(lease_from_row(row))


def _uuid_or_none(value: str) -> UUID | None:
  try:
    return UUID(value)
  except ValueError:
    return None


async def create_finance_lease(session: AsyncSession, company_id: UUID, user_id: UUID, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Registers the lease (finance_lease_input); answers its row."""
  return await repository.insert_finance_lease(session, company_id, user_id, input_)


async def finance_lease_capitalisation_chosen(session: AsyncSession, company_id: UUID) -> bool:
  """Whether the company capitalises finansiella leasingavtal (20.5) instead of the 20.29 relief."""
  return await settings_repository.finance_lease_capitalisation(session, company_id)


async def book_finance_lease_year(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """Books one financial year: the start of every lease that begins in it, then the year-end adjustment for every lease running
  in it. Answers {initial_entries, year_end_entry}, the year-end one None when nothing moved. Refused while the company has not
  chosen capitalisation, for a year already booked, and for a lease that began before the year without its start booked (its
  earlier year comes first)."""
  if not await finance_lease_capitalisation_chosen(session, company_id):
    raise FinanceLeaseError("FINANCE_LEASE_NOT_ENABLED")
  period_id = UUID(fiscal_period_id)
  period = await fiscal_period_or_raise(session, company_id, period_id)
  if period is None:
    raise FinanceLeaseError("FINANCE_LEASE_NO_PERIOD")
  if await repository.year_is_posted(session, company_id, period_id):
    raise FinanceLeaseError("FINANCE_LEASE_YEAR_ALREADY_POSTED")

  rows = [row for row in await list_finance_leases(session, company_id) if row["start_date"] <= period.period_end]
  starts = [row for row in rows if not row["initial_entry_id"]]
  unbooked = [row["name"] for row in starts if row["start_date"] < period.period_start]
  if unbooked:
    raise FinanceLeaseError("FINANCE_LEASE_START_NOT_BOOKED", {"leases": unbooked})

  initial_entries = [await _book_start(session, company_id, user_id, period.id, row) for row in starts]
  leases = []
  for row in rows:
    lease = lease_from_row(row)
    leases.append(LeaseToBook(lease, accounts_from_row(row), accrued_interest_at(lease, lease_schedule(lease), period.period_start)))
  year_end_entry = await book_finance_leases_year_end(
    session, company_id, user_id, fiscal_period_id=period.id, period_start=period.period_start, period_end=period.period_end, leases=leases
  )
  await repository.record_posted_year(session, company_id, period_id, year_end_entry["id"] if year_end_entry else None)
  return {"initial_entries": initial_entries, "year_end_entry": year_end_entry}


async def _book_start(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str, row: Mapping[str, Any]) -> engine.Entry:
  """The asset and liability of a lease that begins in the year (20.5), linked to the lease."""
  lease, accounts = lease_from_row(row), accounts_from_row(row)
  schedule = lease_schedule(lease)
  entry = await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: _initial_recognition_event(lease.start_date, schedule.initial_asset),
    input_={
      "fiscal_period_id": fiscal_period_id,
      "entry_date": lease.start_date,
      "description": f"Finansiellt leasingavtal {lease.name}: tillgång och skuld",
      "source_type": "system",
      "voucher_series": "A",
      "lines": initial_recognition_lines(lease, schedule, accounts, row["direct_cost_account"] or accounts.lease_cost),
    },
  )
  await repository.link_initial_entry(session, company_id, lease.id, entry["id"])
  return entry


def _initial_recognition_event(start_date: str, amount: Decimal) -> BusinessEventDraft:
  evidence = posting_evidence(link_basis_columns("user_created"))
  return {
    "kind": "ledger.system",
    "category": None,
    "occurredOn": start_date,
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": evidence["evidence"],
    "pendingOperationId": evidence["pendingOperationId"],
    "mappingVersion": mapping_version("financeLease"),
    "jurisdiction": "SE",
  }
