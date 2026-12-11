"""Switching a package on or off for a company (the set_company_package_choice RPC, tenancy).

Stub (PLAN 4.10) for platform.tests.09 (tests/pg/package-winding-down): tenancy ports the RPC with its callers.
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def set_company_package_choice(
  session: AsyncSession,
  company_id: UUID,
  package_id: str,
  enabled: bool,
  source: str,
  decided_by: UUID,
  actor_type: str | None = None,
  actor_label: str | None = None,
  pending_operation_id: UUID | None = None,
) -> dict[str, Any]:
  """The `set_company_package_choice(p_company_id, p_package_id, p_enabled, p_source, p_decided_by, p_actor_type,
  p_actor_label, p_pending_operation_id)` RPC (db_objects: tenancy, python_service): `{ok, unchanged, enabled, code?}`,
  the company_capability_config change audited as 'Switched package off: <id>'."""
  raise PortStub("function:set_company_package_choice")
