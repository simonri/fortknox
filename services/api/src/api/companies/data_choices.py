"""A company's data choices (AI, data pooling, data contribution), stored in company_capability_config.

Stub until tenancy ports the set_company_data_choice RPC (db_objects python_service; docs/port/manifest/stubs/platform.csv,
needed by platform.tests.08 for tests/pg/legal-acceptances-and-data-choices).
"""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def set_company_data_choice(
  session: AsyncSession,
  company_id: UUID,
  key: str,
  enabled: bool,
  decided_by: UUID,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> dict[str, Any]:
  """The set_company_data_choice(p_company_id, p_key, p_enabled, p_decided_by, p_actor_type, p_actor_label) RPC
  (migration 20261021170000): `key` must be one of 'ai', 'data:pooling', 'data:contribution' ({ok: false, code:
  'DATA_CHOICE_UNKNOWN'}), then `decided_by` the company's owner or admin ({ok: false, code:
  'DATA_CHOICE_ADMIN_REQUIRED'}). A choice equal to the stored state, or to the default when nothing is stored (ai and
  pooling on, contribution off), writes nothing: {ok: true, unchanged: true, key, enabled}. Otherwise it upserts the
  company_capability_config row (source 'company', decided_by, the actor, decided_at now) with an audit_log row (INSERT
  or UPDATE, user_id decided_by, old and new state, description 'Switched data choice on|off: <key>') and returns
  {ok: true, unchanged: false, key, enabled, previous_enabled, capability_config_id, decided_at}."""
  raise PortStub("function:set_company_data_choice")
