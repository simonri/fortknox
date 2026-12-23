"""Finansiella leasingavtal hos leasetagaren (K3 kapitel 20): the register and the year's booking
(src/lib/bokslut/leasing/register.ts, finance-lease.ts and schemas.ts).

Stub (PLAN 4.10) for the finance-leases routes of bookkeeping.api.13: the closing module ports the files. The body
schemas, the default accounts and the refusal type are owner-value stubs (RULINGS ruling 1), pinned to schemas.ts by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub.
"""

from dataclasses import dataclass, field
from typing import Annotated, Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.api_schemas._shared import one_of
from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema
from api.common.port_stub import PortStub
from api.common.zod import RefineCtx, ZBool, ZInt, ZMoney, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, trim, uuid, zod_refine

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
  from api.common.zod import zod_output

  return {"direct_cost_account": None, **zod_output(body)}


class BookFinanceLeaseYearSchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()]


class FinanceLeaseError(Exception):
  """A refusal with its structured-error code (FINANCE_LEASE_*)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


@dataclass(frozen=True, slots=True)
class LeaseSchedule:
  """finance-lease.ts leaseSchedule's result: `rows` are {index, date, payment, interest, amortisation, liability}."""

  initial_asset: Any
  initial_liability: Any
  depreciation_months: int
  rows: list[dict[str, Any]] = field(default_factory=list)


async def list_finance_leases(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  raise PortStub("src/lib/bokslut/leasing/register.ts:listFinanceLeases")


async def get_finance_lease(session: AsyncSession, company_id: UUID, lease_id: str) -> tuple[dict[str, Any], LeaseSchedule]:
  """getFinanceLease: the row and its schedule; FinanceLeaseError FINANCE_LEASE_NOT_FOUND for an unknown or malformed id."""
  raise PortStub("src/lib/bokslut/leasing/register.ts:getFinanceLease")


async def create_finance_lease(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/leasing/register.ts:createFinanceLease")


async def finance_lease_capitalisation_chosen(session: AsyncSession, company_id: UUID) -> bool:
  raise PortStub("src/lib/bokslut/leasing/register.ts:financeLeaseCapitalisationChosen")


async def book_finance_lease_year(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """bookFinanceLeaseYear: `{initial_entries, year_end_entry}`, verifikat rows (the year-end one None when nothing moved)."""
  raise PortStub("src/lib/bokslut/leasing/register.ts:bookFinanceLeaseYear")


def lease_from_row(row: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/leasing/register.ts:leaseFromRow")


def lease_schedule(lease: Any) -> LeaseSchedule:
  raise PortStub("src/lib/bokslut/leasing/finance-lease.ts:leaseSchedule")
