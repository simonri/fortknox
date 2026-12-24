"""Port of tests/pg/vat-check-reviews.pg.test.ts: a person reviews a VAT warning for a period, in their own name.

- the RLS policies are the app's (PLAN 4.1 step 4, 4.2): reads through company_scope, the INSERT policy in
  insert_vat_check_review_row (a browser session writes in its active company, with a writing role and in its own name; an
  approved agent proposal was written as the service role).
- "has no update or delete for a browser session" and the anon read asserted 42501 for the client roles, which Fortknox does
  not have. What stays is that another company's member sees no row and reaches none.
- the CHECKs, the audit trigger and the pending_operations type are plain SQL.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.vat import VatCheckReview
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_user, refused, scalar, seed_company
from api.vat.check_review_store import insert_vat_check_review_row, list_vat_check_reviews
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FINGERPRINT = "v1:0123456789abcdef"
PERIOD: Any = {"type": "yearly", "start": "2025-10-19", "end": "2026-09-30"}


async def store(session: AsyncSession, company_id: UUID, actor: UUID, action: Any = "reviewed", *, source: Any = "web", note: str | None = None) -> None:
  await insert_vat_check_review_row(
    session,
    company_id=company_id,
    period=PERIOD,
    check_code="RC_BASIS_MISSING",
    action=action,
    fingerprint=FINGERPRINT,
    note=note,
    source=source,
    actor=actor,
  )


async def insert_raw(session: AsyncSession, seeded: Seeded, **columns: Any) -> UUID:
  row = {
    "company_id": seeded.company_id,
    "period_type": "yearly",
    "period_start": date(2025, 10, 19),
    "period_end": date(2026, 9, 30),
    "check_code": "RC_BASIS_MISSING",
    "action": "reviewed",
    "fingerprint": FINGERPRINT,
    "note": None,
    "source": "web",
    "actor": seeded.user_id,
    **columns,
  }
  names = ", ".join(row)
  return await scalar(session, f"INSERT INTO vat_check_reviews ({names}) VALUES ({', '.join(f':{name}' for name in row)}) RETURNING id", **row)


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def add_member(session: AsyncSession, seeded: Seeded, role: str) -> UUID:
  user_id = await insert_user(session)
  await insert_company_member(session, seeded.company_id, user_id, role)
  return user_id


class TestVatCheckReviews:
  async def test_lets_a_writing_member_review_and_withdraw_in_their_own_name_and_read_it_back(self, session: AsyncSession, seeded: Seeded) -> None:
    for actor in (seeded.user_id, await add_member(session, seeded, "member")):
      async with company_scope(session, actor, seeded.company_id):
        await store(session, seeded.company_id, actor, note="Basbeloppet finns i A61")
        await store(session, seeded.company_id, actor, "withdrawn")
        rows = (await session.execute(select(VatCheckReview.action, VatCheckReview.fingerprint).where(VatCheckReview.actor == actor))).all()
        assert {tuple(row) for row in rows} == {("reviewed", FINGERPRINT), ("withdrawn", None)}

  async def test_refuses_a_viewer_a_review_in_someone_elses_name_and_a_company_that_is_not_the_active_one(self, session: AsyncSession, seeded: Seeded) -> None:
    viewer = await add_member(session, seeded, "viewer")
    member = await add_member(session, seeded, "member")
    # The owner of a second company, with the first one active, cannot write into the second.
    other = await insert_company(session, seeded.user_id)
    await insert_company_member(session, other, seeded.user_id, "owner")
    for caller, company_id, actor in (
      (viewer, seeded.company_id, viewer),
      (member, seeded.company_id, seeded.user_id),
      (seeded.user_id, other, seeded.user_id),
    ):
      async with company_scope(session, caller, seeded.company_id):
        with pytest.raises(PermissionError, match="row-level security"):
          await store(session, company_id, actor)
    assert await scalar(session, "SELECT count(*) FROM vat_check_reviews WHERE company_id = ANY(:c)", c=[seeded.company_id, other]) == 0

  async def test_hides_a_companys_reviews_from_other_companies_and_lets_the_server_write_an_approved_proposal(
    self, session: AsyncSession, seeded: Seeded
  ) -> None:
    review_id = await insert_raw(session, seeded, check_code="RC_INPUT_VAT_MISMATCH")
    outsider = await seed_company(session)
    for company_id in (outsider.company_id, seeded.company_id):
      async with company_scope(session, outsider.user_id, company_id):
        assert (await session.execute(select(func.count()).select_from(VatCheckReview))).scalar_one() == 0
        assert await list_vat_check_reviews(session, seeded.company_id, PERIOD) == []
        change = update(VatCheckReview).where(VatCheckReview.id == review_id).values(fingerprint="v1:ffffffffffffffff")
        await session.execute(change, execution_options={"synchronize_session": False})
        await session.execute(delete(VatCheckReview).where(VatCheckReview.id == review_id), execution_options={"synchronize_session": False})
    assert await scalar(session, "SELECT fingerprint FROM vat_check_reviews WHERE id = :id", id=review_id) == FINGERPRINT

    # An approved agent proposal is written by the server as the service role.
    await store(session, seeded.company_id, seeded.user_id, source="agent")
    (review,) = [r for r in await list_vat_check_reviews(session, seeded.company_id, PERIOD) if r["check_code"] == "RC_BASIS_MISSING"]
    assert (review["source"], review["reviewed_by"]) == ("agent", str(seeded.user_id))

  @pytest.mark.parametrize(
    "columns",
    [
      # A review needs a fingerprint; a withdrawal has none.
      {"fingerprint": None},
      {"action": "withdrawn"},
      {"fingerprint": "deadbeef"},
      {"check_code": "rc basis"},
      {"action": "dismissed"},
      {"source": "api_key"},
      {"note": "x" * 1001},
      {"period_type": "monthly", "period_start": date(2026, 3, 31), "period_end": date(2026, 3, 1)},
    ],
  )
  async def test_keeps_code_action_fingerprint_source_and_period_to_their_shapes(self, session: AsyncSession, seeded: Seeded, columns: dict[str, Any]) -> None:
    async with refused(session, "check constraint") as refusal:
      await insert_raw(session, seeded, **columns)
    assert refusal.sqlstate == "23514"

  async def test_audits_each_row(self, session: AsyncSession, seeded: Seeded) -> None:
    review_id = await insert_raw(session, seeded, note="Granskad")
    assert await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'vat_check_reviews' AND record_id = :id", id=review_id) == 1

  async def test_lets_the_staged_tools_type_into_pending_operations(self, session: AsyncSession, seeded: Seeded) -> None:
    staged = await scalar(
      session,
      """
      INSERT INTO pending_operations (user_id, company_id, operation_type, title)
      VALUES (:u, :c, 'mark_vat_check_reviewed', 'Markera momsvarning som granskad') RETURNING operation_type
      """,
      u=seeded.user_id,
      c=seeded.company_id,
    )
    assert staged == "mark_vat_check_reviewed"
