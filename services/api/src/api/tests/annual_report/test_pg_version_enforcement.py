"""Port of tests/pg/annual-report-versions.pg.test.ts: the kept triggers of the annual report profile, its versions, signer slots
and validation runs, with create_annual_report_version and create_annual_report_version_with_signatures as
api.annual_report.version_service.

RLS is the company scope for reads and the services' own checks for writes (PLAN 4.2). There is no authenticated or service_role
database role (PLAN 4.1 step 4): where a policy or grant kept a member from finalizing a version or from writing signature
evidence, no service takes that from a caller, which is what those cases assert here. The two functions' status argument is gone
with them: a draft is what create_draft_version makes, and create_final_version locks or raises."""

import asyncio
import inspect
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from api.annual_report import repository
from api.annual_report.profile_service import get_annual_report_profile, upsert_annual_report_profile
from api.annual_report.signature_service import create_signature_request
from api.annual_report.version_service import VersionContent, create_draft_version, create_final_version
from api.common.db.postgres import create_async_engine
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.closing import AnnualReportProfile, AnnualReportValidationRun, AnnualReportVersion, ArsredovisningSignatureRequest
from api.parties.rpc import RpcError
from api.tests.closing.write_paths import files_that
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, refused, scalar, seed_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import delete, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

ANNA = ("Styrelseledamot", "Anna Andersson")
ERIK = ("VD", "Erik Eriksson")


class Version(NamedTuple):
  id: UUID
  number: int
  status: str


def content_of(seed: Seeded, fill: str = "a", validation: dict[str, Any] | None = None) -> VersionContent:
  entry_point = "k2-ab-risbs-2024-09-12"
  return {
    "schema_version": "1.0",
    "framework": "k2",
    "report_data": {
      "accounting_framework": "k2",
      "company": {"name": "Test AB", "org_number": "556012-5790"},
      "fiscal_period": {"id": str(seed.fiscal_period_id), "period_start": "2025-01-01", "period_end": "2025-12-31"},
    },
    "ixbrl_data": {"entryPointId": entry_point},
    "content_hash": fill * 64,
    "taxonomy_version": "2024-09-12",
    "entry_point": entry_point,
    "validation_summary": validation or {"stage": "draft", "ok": True, "error_count": 0, "warning_count": 0, "issues": []},
  }


async def draft_version(session: AsyncSession, seed: Seeded, fill: str = "a") -> Version:
  async with company_scope(session, seed.user_id, seed.company_id):
    row = await create_draft_version(session, seed.company_id, seed.fiscal_period_id, seed.user_id, content_of(seed, fill))
  return Version(row.id, row.version_number, row.status)


async def confirm_roster(session: AsyncSession, seed: Seeded) -> datetime:
  confirmed: datetime = await scalar(
    session,
    """
    INSERT INTO annual_report_profiles (company_id, fiscal_period_id, user_id, is_in_liquidation, signer_roster_confirmed_at)
    VALUES (:c, :p, :u, false, now())
    ON CONFLICT (company_id, fiscal_period_id) DO UPDATE SET signer_roster_confirmed_at = now()
    RETURNING signer_roster_confirmed_at
    """,
    c=seed.company_id,
    p=seed.fiscal_period_id,
    u=seed.user_id,
  )
  return confirmed


async def final_version(session: AsyncSession, seed: Seeded, fill: str = "a") -> Version:
  """Locked for signing, against a roster confirmed and a validation green now."""
  confirmed = await confirm_roster(session, seed)
  validation: dict[str, Any] = {
    "stage": "signing",
    "ok": True,
    "error_count": 0,
    "warning_count": 0,
    "issues": [],
    "digital_filing_eligible": True,
    "digital_issues": [],
    "profile": {
      "company_id": str(seed.company_id),
      "fiscal_period_id": str(seed.fiscal_period_id),
      "signer_roster_confirmed_at": confirmed.isoformat(),
    },
    "disclosures": {},
    "eligibility": {},
  }
  row = await create_final_version(session, seed.company_id, seed.fiscal_period_id, seed.user_id, content_of(seed, fill, validation))
  version = Version(row.id, row.version_number, row.status)
  session.expire_all()
  return version


async def add_slot(session: AsyncSession, seed: Seeded, slot: tuple[str, str] = ANNA) -> UUID:
  """The member names a signer."""
  async with company_scope(session, seed.user_id, seed.company_id):
    row = await create_signature_request(session, seed.company_id, seed.user_id, seed.fiscal_period_id, role=slot[0], signer_name=slot[1])
  return UUID(row["id"])


async def sign(session: AsyncSession, slot_id: UUID, user_id: UUID, *, days: int = 0, reference: str = "archive:A-1") -> None:
  await session.execute(
    text("""
      UPDATE arsredovisning_signature_requests
      SET status = 'signed', signed_at = now() + make_interval(days => :days), signing_method = 'paper_original', evidence_reference = :reference,
          evidence_recorded_by = :u, evidence_recorded_at = now()
      WHERE id = :id
    """),
    {"id": slot_id, "u": user_id, "days": days, "reference": reference},
  )


async def set_status(session: AsyncSession, version_id: UUID, status: str) -> None:
  await session.execute(text("UPDATE annual_report_versions SET status = :s WHERE id = :id"), {"s": status, "id": version_id})
  session.expire_all()


async def status_of(session: AsyncSession, version_id: UUID) -> str:
  return str(await scalar(session, "SELECT status FROM annual_report_versions WHERE id = :id", id=version_id))


async def slots_of(session: AsyncSession, version_id: UUID) -> list[tuple[str, str, str]]:
  statement = text("SELECT role, signer_name, status FROM arsredovisning_signature_requests WHERE annual_report_version_id = :v ORDER BY role")
  return [(row.role, row.signer_name, row.status) for row in await session.execute(statement, {"v": version_id})]


async def rows_changed(session: AsyncSession, statement: Any) -> int:
  result = await session.execute(statement.execution_options(synchronize_session=False))
  assert isinstance(result, CursorResult)
  return result.rowcount


async def add_validation_run(session: AsyncSession, seed: Seeded, version_id: UUID) -> UUID:
  run = AnnualReportValidationRun(
    company_id=seed.company_id,
    fiscal_period_id=seed.fiscal_period_id,
    version_id=version_id,
    user_id=seed.user_id,
    validation_layer="local",
    status="passed",
  )
  session.add(run)
  await session.flush()
  return run.id


@pytest_asyncio.fixture
async def owner(session: AsyncSession) -> Seeded:
  return await seed_company(session)


class TestProfile:
  async def test_isolates_profiles_by_membership_and_rejects_cross_company_period_links(self, session: AsyncSession, owner: Seeded) -> None:
    stranger, viewer = await insert_user(session), await insert_user(session)
    await insert_company_member(session, owner.company_id, viewer, "viewer")

    async def answer(user_id: UUID, public: bool) -> None:
      async with company_scope(session, user_id, owner.company_id):
        await upsert_annual_report_profile(session, owner.company_id, user_id, owner.fiscal_period_id, {"is_public_limited_company": public})

    async def seen(user_id: UUID) -> list[bool | None]:
      async with company_scope(session, user_id, owner.company_id):
        return list(await session.scalars(select(AnnualReportProfile.is_public_limited_company)))

    await answer(owner.user_id, False)
    assert await seen(owner.user_id) == [False]
    assert await seen(stranger) == []
    assert await seen(viewer) == [False]
    with pytest.raises(RpcError, match="row-level security"):
      await answer(viewer, True)
    assert await seen(viewer) == [False]
    assert files_that("delete", AnnualReportProfile) == set()

    second = await seed_company(session)
    async with refused(session, "does not belong to annual report company"):
      await upsert_annual_report_profile(session, owner.company_id, owner.user_id, second.fiscal_period_id, {})

  async def test_invalidates_representative_confirmation_when_the_draft_signer_roster_changes(self, session: AsyncSession, owner: Seeded) -> None:
    await confirm_roster(session, owner)
    await add_slot(session, owner)
    profile = await get_annual_report_profile(session, owner.company_id, owner.fiscal_period_id)
    assert profile["signer_roster_confirmed_at"] is None


class TestVersions:
  async def test_allocates_sequential_versions_deduplicates_content_and_finalizes_a_draft_atomically(self, session: AsyncSession, owner: Seeded) -> None:
    first = await draft_version(session, owner)
    assert (first.number, first.status) == (1, "draft")
    await add_slot(session, owner)
    assert await final_version(session, owner) == Version(first.id, 1, "ready_for_signature")
    assert await slots_of(session, first.id) == [(*ANNA, "pending")]
    second = await draft_version(session, owner, "b")
    assert (second.number, second.status) == (2, "draft")

  async def test_does_not_finalize_a_version_without_a_signer_roster(self, session: AsyncSession, owner: Seeded) -> None:
    with pytest.raises(RpcError, match="requires at least one signer slot"):
      await final_version(session, owner)
    assert await scalar(session, "SELECT count(*) FROM annual_report_versions WHERE company_id = :c", c=owner.company_id) == 0

  async def test_keeps_finalization_behind_the_service_and_rejects_forged_validation(self, session: AsyncSession, owner: Seeded) -> None:
    await add_slot(session, owner)
    await confirm_roster(session, owner)
    forged = content_of(owner, "e", {"ok": True, "issues": []})
    with pytest.raises(RpcError, match="complete server validation snapshot"):
      await create_final_version(session, owner.company_id, owner.fiscal_period_id, owner.user_id, forged)
    assert await scalar(session, "SELECT count(*) FROM annual_report_versions WHERE company_id = :c", c=owner.company_id) == 0

  async def test_a_draft_never_bypasses_the_signer_preparation(self, session: AsyncSession, owner: Seeded) -> None:
    slot_id = await add_slot(session, owner)
    assert (await draft_version(session, owner, "c")).status == "draft"
    bound = await scalar(session, "SELECT annual_report_version_id FROM arsredovisning_signature_requests WHERE id = :id", id=slot_id)
    assert bound is None

  async def test_finalization_leaves_a_draft_a_draft_unless_it_locks_it(self, session: AsyncSession, owner: Seeded) -> None:
    await add_slot(session, owner)
    draft = await draft_version(session, owner, "f")
    with pytest.raises(RpcError, match="complete server validation snapshot"):
      await create_final_version(session, owner.company_id, owner.fiscal_period_id, owner.user_id, content_of(owner, "f"))
    assert await status_of(session, draft.id) == "draft"
    assert (await final_version(session, owner, "f")).status == "ready_for_signature"

  async def test_keeps_version_content_immutable_and_blocks_deletion(self, session: AsyncSession, owner: Seeded) -> None:
    version = await draft_version(session, owner)
    async with company_scope(session, owner.user_id, owner.company_id):
      async with refused(session, "content is immutable"):
        await session.execute(update(AnnualReportVersion).where(AnnualReportVersion.id == version.id).values(report_data={"changed": True}))
      # Accounted's missing DELETE policy left a member's delete at 0 rows; the kept trigger refuses it.
      async with refused(session, "retained as immutable accounting information"):
        await session.execute(delete(AnnualReportVersion).where(AnnualReportVersion.id == version.id))
    other = await seed_company(session)
    async with company_scope(session, other.user_id, other.company_id):
      assert await rows_changed(session, update(AnnualReportVersion).where(AnnualReportVersion.id == version.id).values(status="superseded")) == 0
    assert await status_of(session, version.id) == "draft"
    async with refused(session, "retained as immutable accounting information"):
      await session.execute(text("DELETE FROM annual_report_versions WHERE id = :id"), {"id": version.id})
    async with refused(session):
      await session.execute(text("DELETE FROM fiscal_periods WHERE id = :id"), {"id": owner.fiscal_period_id})

  async def test_supersedes_an_older_signed_version_when_a_corrected_version_is_locked(self, session: AsyncSession, owner: Seeded) -> None:
    slot_id = await add_slot(session, owner)
    first = await final_version(session, owner)
    await sign(session, slot_id, owner.user_id)
    assert await status_of(session, first.id) == "signed"
    correction = await final_version(session, owner, "b")
    assert (correction.number, correction.status) == (2, "ready_for_signature")
    assert await status_of(session, first.id) == "superseded"

  async def test_keeps_the_signer_slots_of_a_version_when_the_same_content_is_locked_again(self, session: AsyncSession, owner: Seeded) -> None:
    """PH 186."""
    for slot in (ANNA, ERIK):
      await add_slot(session, owner, slot)
    roster = [(*ANNA, "pending"), (*ERIK, "pending")]
    first = await final_version(session, owner)
    # An owner reopen supersedes the locked version; its pending slots stay with it.
    await set_status(session, first.id, "superseded")
    # The first lock after the supersede copies the roster onto the new version.
    relocked = await final_version(session, owner, "b")
    assert (relocked.number, relocked.status) == (2, "ready_for_signature")
    assert await slots_of(session, relocked.id) == roster
    # Locking the same content again returns that version and leaves its slots as they are.
    assert await final_version(session, owner, "b") == relocked
    assert await slots_of(session, relocked.id) == roster
    assert await slots_of(session, first.id) == roster


class TestSignerSlots:
  async def test_keeps_signature_evidence_behind_the_service(self, session: AsyncSession, owner: Seeded) -> None:
    slot_id = await add_slot(session, owner)
    version = await final_version(session, owner)
    # A member adds a signer by role and name alone: no status, version or evidence with it.
    settable = [name for name, argument in inspect.signature(create_signature_request).parameters.items() if argument.kind is argument.KEYWORD_ONLY]
    assert settable == ["role", "signer_name"]
    # The slot of a locked version is no longer the member's to remove.
    async with company_scope(session, owner.user_id, owner.company_id):
      assert await repository.delete_roster_request(session, owner.company_id, owner.fiscal_period_id, slot_id) is False
    assert await slots_of(session, version.id) == [(*ANNA, "pending")]

  async def test_limits_roster_edits_to_blank_pending_unbound_inserts_and_deletes(self, session: AsyncSession, owner: Seeded) -> None:
    viewer, other = await insert_user(session), await seed_company(session)
    await insert_company_member(session, owner.company_id, viewer, "viewer")
    slot_id = await add_slot(session, owner)
    blank = "SELECT status || coalesce(evidence_reference, '') || coalesce(annual_report_version_id::text, '') FROM arsredovisning_signature_requests"
    assert await scalar(session, f"{blank} WHERE id = :id", id=slot_id) == "pending"

    renaming = update(ArsredovisningSignatureRequest).where(ArsredovisningSignatureRequest.id == slot_id).values(signer_name="Changed signer")
    async with company_scope(session, other.user_id, other.company_id):
      assert await rows_changed(session, renaming) == 0
    async with company_scope(session, viewer, owner.company_id):
      async with refused(session, "row-level security") as refusal:
        await session.execute(renaming)
      assert refusal.sqlstate == "42501"
      assert len((await session.scalars(select(ArsredovisningSignatureRequest.id))).all()) == 1

    async with company_scope(session, owner.user_id, owner.company_id):
      assert await repository.delete_roster_request(session, owner.company_id, owner.fiscal_period_id, slot_id) is True
    assert await scalar(session, "SELECT count(*) FROM arsredovisning_signature_requests WHERE id = :id", id=slot_id) == 0

  async def test_requires_version_bound_signature_evidence_and_freezes_signed_rows(self, session: AsyncSession, owner: Seeded) -> None:
    slot_id = await add_slot(session, owner)
    version = await final_version(session, owner)
    async with refused(session, "before every locked signer has signed"):
      await set_status(session, version.id, "signed")
    async with refused(session, "signature_evidence_consistency"):
      await session.execute(text("UPDATE arsredovisning_signature_requests SET status = 'signed', signed_at = now() WHERE id = :id"), {"id": slot_id})
    for days in (-1, 1):
      async with refused(session, "Signature date must be between version finalization and today"):
        await sign(session, slot_id, owner.user_id, days=days)
    await sign(session, slot_id, owner.user_id)
    assert await status_of(session, version.id) == "signed"
    async with refused(session, "(?i)cannot modify a signed signature request"):
      await session.execute(text("UPDATE arsredovisning_signature_requests SET evidence_reference = 'changed' WHERE id = :id"), {"id": slot_id})

  async def test_rejects_signature_evidence_after_the_linked_version_stops_accepting_signatures(self, session: AsyncSession, owner: Seeded) -> None:
    slot_id = await add_slot(session, owner)
    version = await final_version(session, owner)
    await set_status(session, version.id, "superseded")
    async with refused(session, "(?i)annual report version is not ready for signature evidence"):
      await sign(session, slot_id, owner.user_id)


class TestValidationRuns:
  async def test_rejects_validation_rows_linked_to_another_company_version(self, session: AsyncSession, owner: Seeded) -> None:
    second = await seed_company(session)
    version = await draft_version(session, owner)
    async with refused(session, "belongs to another company or period"):
      await add_validation_run(session, second, version.id)

  async def test_keeps_validation_history_insert_only(self, session: AsyncSession, owner: Seeded) -> None:
    """No code changes or deletes a run, and another company neither sees, changes, deletes nor adds one."""
    other = await seed_company(session)
    version = await draft_version(session, owner)
    async with company_scope(session, owner.user_id, owner.company_id):
      run_id = await add_validation_run(session, owner, version.id)
      assert list(await session.scalars(select(AnnualReportValidationRun.id))) == [run_id]
    assert files_that("update", AnnualReportValidationRun) == files_that("delete", AnnualReportValidationRun) == set()

    run = AnnualReportValidationRun
    async with company_scope(session, other.user_id, other.company_id):
      assert list(await session.scalars(select(run.id))) == []
      assert await rows_changed(session, update(run).where(run.id == run_id).values(status="failed")) == 0
      assert await rows_changed(session, delete(run).where(run.id == run_id)) == 0
      with pytest.raises(CrossTenantWriteError):
        async with session.begin_nested():
          await add_validation_run(session, owner, version.id)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "annual_report_versions") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  engine = create_async_engine(dsn=scratch_url, application_name="test_annual_report_versions", pool_size=4, pool_recycle=-1)
  try:
    yield engine
  finally:
    await engine.dispose()


async def wait_for_advisory_lock(engine: AsyncEngine, pid: int) -> None:
  async with engine.connect() as connection:
    probe = await connection.execution_options(isolation_level="AUTOCOMMIT")
    for _ in range(150):
      if await probe.scalar(text("SELECT wait_event FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}) == "advisory":
        return
      await asyncio.sleep(0.02)
  raise AssertionError(f"Backend {pid} did not wait for the annual report advisory lock")


async def test_serializes_concurrent_final_signatures_and_completes_the_version_exactly_once(engine: AsyncEngine) -> None:
  async with AsyncSession(engine, expire_on_commit=False) as setup:
    seed = await seed_company(setup)
    first_slot, second_slot = await add_slot(setup, seed, ANNA), await add_slot(setup, seed, ERIK)
    version = await final_version(setup, seed)
    await setup.commit()

  async with AsyncSession(engine) as first, AsyncSession(engine) as second:
    # A lock never released fails the test instead of hanging it.
    await second.execute(text("SET LOCAL statement_timeout = '8s'"))
    pid = await scalar(second, "SELECT pg_backend_pid()")
    await sign(first, first_slot, seed.user_id)
    pending = asyncio.create_task(sign(second, second_slot, seed.user_id, reference="archive:A-2"))
    await wait_for_advisory_lock(engine, pid)
    await first.commit()
    await pending
    await second.commit()

  async with AsyncSession(engine) as reader:
    assert await status_of(reader, version.id) == "signed"
    completions = "SELECT count(*) FROM audit_log WHERE table_name = 'annual_report_versions' AND record_id = :id AND new_state->>'status' = 'signed'"
    assert await scalar(reader, completions, id=version.id) == 1
