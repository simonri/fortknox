"""The behandlingshistorik report's source reads (src/lib/reports/behandlingshistorik.ts, and the
behandlingshistorik_sources / behandlingshistorik_decisions RPCs of migration 20261023094050, python_service).

Stubs (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_behandlingshistorik_sources.py);
reports.api.03 ports them with the report. AUDITED_TABLES and GLOBAL_ACTIONS are read through functions until then, so
no copy of the report's lists exists before its port: the port may replace them with the constants and update the test.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


def audited_tables() -> tuple[str, ...]:
  raise PortStub("src/lib/reports/behandlingshistorik.ts:AUDITED_TABLES")


def global_actions() -> tuple[str, ...]:
  raise PortStub("src/lib/reports/behandlingshistorik.ts:GLOBAL_ACTIONS")


def audit_row_to_event(row: Mapping[str, Any]) -> dict[str, Any] | None:
  """auditRowToEvent: the report's event of an audit_log row (`details` its Swedish lines), None for a row that is none. Needed by
  closing.api.15 (tests/closing/test_contract_revenue_methods.py)."""
  raise PortStub("src/lib/reports/behandlingshistorik.ts:auditRowToEvent")


async def behandlingshistorik_sources(
  session: Any, company_id: UUID, fiscal_period_id: UUID, from_at: datetime, to_at: datetime, fiscal_year: bool
) -> dict[str, list[dict[str, Any]]]:
  """{entries, audit, audit_outside, rattelse} for the caller's company (empty arrays for a caller outside it)."""
  raise PortStub("supabase/migrations/20261023094050:behandlingshistorik_sources")


async def behandlingshistorik_decisions(
  session: Any, company_id: UUID, fiscal_period_id: UUID, from_at: datetime, to_at: datetime, fiscal_year: bool
) -> dict[str, list[dict[str, Any]]]:
  """{rows, entries, operations, legacy_by_entry, legacy_by_registration} for the caller's company."""
  raise PortStub("supabase/migrations/20261023094050:behandlingshistorik_decisions")
