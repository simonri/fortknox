"""The company's roles over time (ABL 8 kap.; load_roles is api.corporate.service.load_roles) (src/lib/bolaget/roles.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.dates import add_days_iso
from api.common.port_stub import PortStub


def active_on(row: Mapping[str, Any], as_of: str) -> bool:
  """Whether a dated row (valid_from, valid_to, both inclusive, either open) holds on a day."""
  return (row["valid_from"] is None or row["valid_from"] <= as_of) and (row["valid_to"] is None or row["valid_to"] >= as_of)


def day_before(iso: str) -> str:
  return add_days_iso(iso, -1)


async def add_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """addCompanyRole: input_ {party, role, valid_from, registered_at, source, decision_id}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:addCompanyRole")


async def end_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """endCompanyRole: input_ {company_role_id, valid_to, reason}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:endCompanyRole")


async def set_signatory_rule(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """setSignatoryRule: input_ {rule_text, valid_from, registered_at, source, decision_id}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:setSignatoryRule")
