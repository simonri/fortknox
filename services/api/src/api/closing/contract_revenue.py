"""Pågående arbeten (K3 kapitel 23): the company's method, its uppdrag and the year's adjustment
(src/lib/bokslut/pagaende-arbeten/register.ts and schemas.ts).

Stub (PLAN 4.10) for the contract-revenue routes of bookkeeping.api.13: the closing module ports both files. The body
schemas and the refusal type are owner-value stubs (RULINGS ruling 1), pinned to schemas.ts by
tests/parity/bookkeeping/test_parity_bookkeeping_api13.py; every function raises PortStub.
"""

import re
from typing import Annotated, Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema
from api.common.port_stub import PortStub
from api.common.zod import RefineCtx, ZBool, ZMoney, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, refine, trim, uuid, zod_refine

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
  from api.common.zod import zod_output

  return {**dict.fromkeys(_CONTRACT_NULLS), **zod_output(body)}


class BookContractRevenueSchema(ZodModel):
  fiscal_period_id: Annotated[ZString, uuid()]


class ContractRevenueError(Exception):
  """A refusal with its structured-error code (CONTRACT_REVENUE_*)."""

  def __init__(self, code: str, details: dict[str, Any] | None = None) -> None:
    super().__init__(code)
    self.code = code
    self.details = details


async def get_contract_revenue_settings(session: AsyncSession, company_id: UUID) -> dict[str, Any] | None:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:getContractRevenueSettings")


async def save_contract_revenue_settings(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:saveContractRevenueSettings")


async def delete_contract_revenue_settings(session: AsyncSession, company_id: UUID) -> None:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:deleteContractRevenueSettings")


async def list_contracts(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:listContracts")


async def create_contract(session: AsyncSession, company_id: UUID, user_id: UUID, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:createContract")


async def update_contract(session: AsyncSession, company_id: UUID, contract_id: str, input_: dict[str, Any]) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:updateContract")


async def delete_contract(session: AsyncSession, company_id: UUID, contract_id: str) -> None:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:deleteContract")


async def preview_contract_revenue_year(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:previewContractRevenueYear")


async def book_contract_revenue_year(session: AsyncSession, company_id: UUID, user_id: UUID, fiscal_period_id: str) -> dict[str, Any]:
  """bookContractRevenueYear: `{entry}`, the year's verifikat row or None when nothing changed."""
  raise PortStub("src/lib/bokslut/pagaende-arbeten/register.ts:bookContractRevenueYear")
