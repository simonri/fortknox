"""The owner loan register (ABL 21 kap.) (src/lib/bolaget/owner-tax/loans.ts, corporate.api.04).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def create_owner_loan(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createOwnerLoan. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans.ts:createOwnerLoan")


async def update_owner_loan(ctx: OperationContext, patch: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateOwnerLoan: patch with owner_loan_id; only the keys sent. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans.ts:updateOwnerLoan")


async def set_loan_interest(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """setLoanInterest: input_ a LoanInterestBody with owner_loan_id. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/owner-tax/loans.ts:setLoanInterest")
