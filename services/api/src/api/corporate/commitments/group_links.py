"""The group structure (src/lib/commitments/group-links.ts, corporate.api.05).

Stubs for the routes of corporate.api.01, which land before the library."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.common.port_stub import PortStub


async def list_group_links(ctx: OperationContext) -> OperationOutcome:
  """listGroupLinks: data {group_links, applies}. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/group-links.ts:listGroupLinks")


async def create_group_link(ctx: OperationContext, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """createGroupLink. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/group-links.ts:createGroupLink")


async def update_group_link(ctx: OperationContext, group_link_id: str, input_: Mapping[str, Any], *, dry_run: bool) -> OperationOutcome:
  """updateGroupLink. Stub (PLAN 4.10)."""
  raise PortStub("src/lib/commitments/group-links.ts:updateGroupLink")
