"""Port of tests/pg/provider-migration-refused-registers.pg.test.ts (1 case), which ran
tests/pg/sql/provider-migration-refused-registers.sql: a register the provider refuses is recorded with why, the job moves
on, fenced like a saved page, and it still completes with what it got.

Dropped: the script's three has_function_privilege asserts (PLAN 4.1 step 4: no database roles).
"""

from uuid import UUID, uuid4

import pytest
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import refused
from api.tests.import_export.provider_registers import ProviderRegisters
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_records_a_refused_register_with_its_reason_advances_the_cursor_once_keeps_saved_pages_and_completes_the_job(session: AsyncSession) -> None:
  registers = await ProviderRegisters.open(session, "fortnox", "556000-0000")
  await registers.start("customers", "suppliers", "salesInvoices", "supplierInvoices")
  assert registers.job["refused_resources"] == {}

  async def skip(resource: str, page: int, reason: str, *, worker_id: UUID | None = None) -> None:
    job_id, holder, attempt = registers.lease
    await migration.skip_provider_migration_resource(session, job_id, worker_id or holder, attempt, resource, page, reason)  # type: ignore[arg-type]

  async def skip_refused(code: str, resource: str, page: int, reason: str, *, worker_id: UUID | None = None) -> None:
    with pytest.raises(RpcError, match=f"^{code}$"):
      await skip(resource, page, reason, worker_id=worker_id)

  # Only a known reason, for the register and page this attempt is reading, from the worker that holds the lease.
  await skip_refused("MIGRATION_REFUSAL_REASON_INVALID", "customers", 1, "timeout")
  await skip_refused("MIGRATION_CURSOR_CONFLICT", "suppliers", 1, "license")
  await skip_refused("MIGRATION_CURSOR_CONFLICT", "customers", 2, "license")
  await skip_refused("MIGRATION_LEASE_LOST", "customers", 1, "license", worker_id=uuid4())

  # A refusal ends the failure streak a job parked earlier carries.
  await session.execute(
    text("UPDATE migration_jobs SET failures = 3, error_code = 'PROVIDER_RESOURCE_FORBIDDEN' WHERE id = :j"), {"j": registers.job["id"]}
  )
  await skip("customers", 1, "license")
  job = await registers.job_row()
  assert (job["phase"], job["resource_index"], job["next_page"], job["state"]) == ("discover", 2, 1, "running")
  assert (job["failures"], job["error_code"]) == (0, None)
  assert job["refused_resources"] == {"customers": "license"}
  # A replay after a lost acknowledgement moves nothing a second time.
  await skip_refused("MIGRATION_CURSOR_CONFLICT", "customers", 1, "license")

  # Suppliers answer page 1, then refuse page 2 (a right revoked mid-run): the saved page stays and imports.
  await registers.page("suppliers", ["s1"], next_page=2)
  await skip("suppliers", 2, "permission")
  assert (await registers.chunk("s1")).state == "pending"
  await skip("salesInvoices", 1, "license")
  # Refusing the last register ends discovery as its last page would.
  await skip("supplierInvoices", 1, "permission")
  job = await registers.job_row()
  assert (job["phase"], job["resource_index"]) == ("import", 5)
  assert job["refused_resources"] == {"customers": "license", "suppliers": "permission", "salesInvoices": "license", "supplierInvoices": "permission"}
  await skip_refused("MIGRATION_CURSOR_CONFLICT", "supplierInvoices", 1, "permission")

  # A refused register is no failure: the job completes with what the provider handed out, and keeps saying what it did not.
  await registers.commit({"s1": {"row": {"name": "Supplier"}}})
  assert await registers.count("suppliers") == 1
  await registers.advance(4)
  job = await registers.job_row()
  assert (job["state"], job["phase"]) == ("completed", "completed")
  assert "customers" in job["refused_resources"]

  async with refused(session) as refusal:
    await session.execute(text("UPDATE migration_jobs SET refused_resources = '[]'::jsonb WHERE id = :j"), {"j": registers.job["id"]})
  assert refusal.sqlstate == "23514"
