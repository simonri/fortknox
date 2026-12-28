"""The company's roles over time (ABL 8 kap.; load_roles is api.corporate.service.load_roles) (src/lib/bolaget/roles.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def add_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """addCompanyRole: input_ {party, role, valid_from, registered_at, source, decision_id}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:addCompanyRole")


async def end_company_role(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """endCompanyRole: input_ {company_role_id, valid_to, reason}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:endCompanyRole")


async def set_signatory_rule(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """setSignatoryRule: input_ {rule_text, valid_from, registered_at, source, decision_id}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/bolaget/roles.ts:setSignatoryRule")
