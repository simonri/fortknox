"""The liquidity forecast's batch write: the upsert_cash_forecast_rows RPC of migration
20261031121500_cash_forecast_rows.sql (db_objects: platform, python_service; called by src/lib/forecast/rows.ts).

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_cash_forecast_rows.py); reports.api.11 ports
it with src/lib/forecast/rows.ts.
"""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def upsert_cash_forecast_rows(session: Any, company_id: UUID, source: str, created_by: UUID | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """Insert or update forecast rows by (company_id, external_source, external_id) in one statement and answer the
  rows written. A new row takes `source`, confidence 'likely' when none is given, and created_by = the session's user
  when there is one, else `created_by`; an update leaves source and created_by alone, and a row no longer open is
  left as it is (and not answered). The write carries Accounted's RLS INSERT/UPDATE policies: only a writing member
  of the active company (a viewer, or another company than the active one, is refused)."""
  raise PortStub("supabase/migrations/20261031121500_cash_forecast_rows.sql:upsert_cash_forecast_rows")
