"""The customer, supplier and article register imports' runs and their undo (src/lib/import/register-runs.ts).

Stub (PLAN 4.10), needed by invoicing.tests.04 (tests/invoicing/test_pg_invoicer_role.py); import_export.api.08 ports it."""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def undo_register_import(session: Any, company_id: UUID | str, run_id: UUID | str, user_id: UUID | str | None = None) -> dict[str, Any]:
  """The `undo_register_import(p_company_id, p_run_id, p_user_id)` RPC (db_objects, python_service): takes a register import's
  created rows back. Raises RpcError "no write access" (42501) for a caller who may not write in the company, an invoicer among
  them."""
  raise PortStub("supabase/migrations/20261027130000_invoicer_company_role.sql:undo_register_import")
