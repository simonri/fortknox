"""Port of tests/pg/arsredovisning-submissions.pg.test.ts (migration 20260622120000_bolagsverket_arsredovisning_submissions):
who sees the three tables, the freeze after upload and the status machine (GUIDE 5.2.2).

RLS is the company scope's ORM hook (PLAN 4.2): another company's rows are invisible to a read and refused in a flush. The
submissions had no DELETE policy (audit trail), and no code deletes one."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from api.companies.scoping import CrossTenantWriteError, company_scope
from api.models.closing import ArsredovisningSubmission
from api.models.company_lookup import BolagsverketAvtalAcceptance, BolagsverketSubscription
from api.tests.closing.write_paths import files_that
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from sqlalchemy import delete, select, text
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UPLOADED = datetime(2026, 6, 22, 12, tzinfo=UTC)


async def insert_submission(session: AsyncSession, seed: Seeded, *, user_id: UUID | None = None, status: str = "draft", idnummer: str | None = None) -> UUID:
  submission = ArsredovisningSubmission(
    company_id=seed.company_id,
    user_id=user_id or seed.user_id,
    fiscal_period_id=seed.fiscal_period_id,
    taxonomy_version="2024-09-12",
    entry_point="k2-ab-risbs-2024-09-12",
    status=status,
    uploaded_at=UPLOADED if status == "uploaded" else None,
    idnummer=idnummer,
  )
  session.add(submission)
  await session.flush()
  return submission.id


async def change(session: AsyncSession, submission_id: UUID, **values: Any) -> Any:
  """The row after the statement."""
  assignments = ", ".join(f"{name} = :{name}" for name in values)
  statement = text(f"UPDATE arsredovisning_submissions SET {assignments} WHERE id = :id RETURNING *")
  return (await session.execute(statement, {"id": submission_id, **values})).one()


async def visible(session: AsyncSession, user_id: UUID, company_id: UUID, model: type[ArsredovisningSubmission | BolagsverketSubscription]) -> int:
  async with company_scope(session, user_id, company_id):
    return len((await session.scalars(select(model.id).where(model.company_id == company_id))).all())


class TestAccess:
  async def test_members_see_their_company_rows_outsiders_see_nothing(self, session: AsyncSession) -> None:
    seed, outsider = await seed_company(session), await insert_user(session)
    await insert_submission(session, seed)
    assert await visible(session, seed.user_id, seed.company_id, ArsredovisningSubmission) == 1
    assert await visible(session, outsider, seed.company_id, ArsredovisningSubmission) == 0

  async def test_no_code_deletes_a_submission_and_another_companys_delete_touches_nothing(self, session: AsyncSession) -> None:
    seed, other = await seed_company(session), await seed_company(session)
    submission_id = await insert_submission(session, seed)
    assert files_that("delete", ArsredovisningSubmission) == set()
    async with company_scope(session, other.user_id, other.company_id):
      deleted = await session.execute(delete(ArsredovisningSubmission).where(ArsredovisningSubmission.id == submission_id))
    assert isinstance(deleted, CursorResult)
    assert deleted.rowcount == 0
    assert await scalar(session, "SELECT count(*) FROM arsredovisning_submissions WHERE id = :id", id=submission_id) == 1


class TestImmutabilityAfterUpload:
  @pytest.mark.parametrize("tampered", [{"idnummer": "tampered"}, {"taxonomy_version": "2021-10-31"}], ids=["idnummer", "taxonomy_version"])
  async def test_freezes_identity_and_fingerprint_columns_once_uploaded_at_is_set(self, session: AsyncSession, tampered: dict[str, str]) -> None:
    submission_id = await insert_submission(session, await seed_company(session), status="uploaded", idnummer="49679")
    async with refused(session, "kan inte ändras"):
      await change(session, submission_id, **tampered)

  async def test_still_allows_status_tracking_updates_after_upload(self, session: AsyncSession) -> None:
    submission_id = await insert_submission(session, await seed_company(session), status="uploaded")
    assert (await change(session, submission_id, status="inkommen", error_message=None)).status == "inkommen"

  async def test_draft_rows_remain_freely_editable(self, session: AsyncSession) -> None:
    submission_id = await insert_submission(session, await seed_company(session))
    edited = await change(session, submission_id, entry_point="k2-ab-risbs-2024-09-12", taxonomy_version="2021-10-31", kontrollera_utfall="[]")
    assert (edited.entry_point, edited.taxonomy_version, edited.kontrollera_utfall) == ("k2-ab-risbs-2024-09-12", "2021-10-31", [])


class TestAuditSurvivalOnUserDeletion:
  async def test_keeps_the_submission_row_without_its_user_when_the_filing_user_is_deleted(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    # Not the company's creator, so the company itself survives.
    filer = await insert_user(session)
    submission_id = await insert_submission(session, seed, user_id=filer, status="uploaded", idnummer="70001")
    await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": filer})
    kept = (await session.execute(text("SELECT user_id, status, idnummer FROM arsredovisning_submissions WHERE id = :id"), {"id": submission_id})).one()
    assert tuple(kept) == (None, "uploaded", "70001")

  async def test_keeps_avtal_acceptances_without_their_user_when_the_accepting_user_is_deleted(self, session: AsyncSession) -> None:
    seed, acceptor = await seed_company(session), await insert_user(session)
    acceptance = BolagsverketAvtalAcceptance(company_id=seed.company_id, user_id=acceptor, avtalstext_andrad="2017-12-06")
    session.add(acceptance)
    await session.flush()
    await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": acceptor})
    kept = (await session.execute(text("SELECT user_id FROM bolagsverket_avtal_acceptances WHERE id = :id"), {"id": acceptance.id})).one()
    assert kept.user_id is None


class TestStatusMachine:
  async def test_follows_the_documented_flow(self, session: AsyncSession) -> None:
    submission_id = await insert_submission(session, await seed_company(session), status="uploaded")
    for status in ("inkommen", "forelagd", "komplettering", "registrerad"):
      assert (await change(session, submission_id, status=status)).status == status

  async def test_allows_forward_jumps_between_bolagsverket_asserted_statuses(self, session: AsyncSession) -> None:
    """Missed webhooks: uploaded -> komplettering, and inkommen -> komplettering without forelagd."""
    seed = await seed_company(session)
    skip_ahead = await insert_submission(session, seed, status="uploaded")
    assert (await change(session, skip_ahead, status="komplettering")).status == "komplettering"
    received = await insert_submission(session, seed, status="uploaded")
    await change(session, received, status="inkommen")
    assert (await change(session, received, status="komplettering")).status == "komplettering"

  async def test_allows_error_capture_and_retry_transitions(self, session: AsyncSession) -> None:
    submission_id = await insert_submission(session, await seed_company(session), status="kontrollerad")
    failed = await change(session, submission_id, status="error", error_message="inlamning failed")
    assert (failed.status, failed.error_message) == ("error", "inlamning failed")
    assert (await change(session, submission_id, status="draft")).status == "draft"

  async def test_rejects_undocumented_transitions(self, session: AsyncSession) -> None:
    seed = await seed_company(session)
    registered = await insert_submission(session, seed, status="uploaded")
    await change(session, registered, status="registrerad")
    async with refused(session, "Ogiltig statusövergång"):
      await change(session, registered, status="draft")
    draft = await insert_submission(session, seed)
    async with refused(session, "Ogiltig statusövergång"):
      await change(session, draft, status="inkommen")


def acceptance_of(seed: Seeded, user_id: UUID) -> BolagsverketAvtalAcceptance:
  return BolagsverketAvtalAcceptance(company_id=seed.company_id, user_id=user_id, avtalstext_andrad="2017-12-06")


async def test_an_avtal_acceptance_is_insert_once_per_company_user_and_text_and_no_outsiders(session: AsyncSession) -> None:
  seed, outsider = await seed_company(session), await insert_user(session)
  async with company_scope(session, seed.user_id, seed.company_id):
    session.add(acceptance_of(seed, seed.user_id))
    await session.flush()
    async with refused(session, "duplicate key"):
      session.add(acceptance_of(seed, seed.user_id))
      await session.flush()
  # An outsider cannot accept for someone else's company.
  async with company_scope(session, outsider, seed.company_id):
    with pytest.raises(CrossTenantWriteError):
      async with session.begin_nested():
        session.add(acceptance_of(seed, outsider))
        await session.flush()
  assert await scalar(session, "SELECT count(*) FROM bolagsverket_avtal_acceptances WHERE company_id = :c", c=seed.company_id) == 1


async def test_a_subscription_is_unique_per_company_orgnr_url_and_environment_and_seen_by_its_company_only(session: AsyncSession) -> None:
  seed, outsider = await seed_company(session), await insert_user(session)

  async def subscribe(secret: str) -> None:
    session.add(
      BolagsverketSubscription(
        company_id=seed.company_id,
        user_id=seed.user_id,
        orgnr="5560001111",
        url="https://example.test/hook",
        auth_secret=secret,
        environment="test",
        expires_at=datetime(2027, 6, 1, tzinfo=UTC),
      )
    )
    await session.flush()

  await subscribe("s3cret")
  async with refused(session, "duplicate key"):
    await subscribe("other")
  assert await visible(session, seed.user_id, seed.company_id, BolagsverketSubscription) == 1
  assert await visible(session, outsider, seed.company_id, BolagsverketSubscription) == 0
