"""Port of tests/pg/arkiv-lint.pg.test.ts (arkiv phase 6): the findings of the nightly lint, the autonomy levels, and what phase
6 added to agreements, obligations and classifications.

Accounted's RLS read policies are the company scope here (PLAN 4.1 step 4, 4.2). The arkiv_findings_guard trigger is kept, but
it holds only the `authenticated` role, which no Fortknox connection uses: the member cases run it under a role of that name
that lives in the test's transaction, and close_finding, the member's one write path, is held to the same outcome. Not ported,
as RLS plumbing with no counterpart: the member UPDATE of arkiv_autonomy touching nothing (only the lint writes it).
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.arkiv.repository import close_finding
from api.companies.scoping import company_scope
from api.models.arkiv import ArkivAutonomy, ArkivFinding
from api.tests.arkiv.conftest import insert, insert_agreement
from api.tests.documents.conftest import insert_classification, insert_doc, rows
from api.tests.fixtures.pg import Seeded, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

KEY = "settings_mismatch:moms_period"


@pytest_asyncio.fixture
async def s(session: AsyncSession) -> Seeded:
  return await seed_company(session)


@pytest_asyncio.fixture
async def finding(session: AsyncSession, s: Seeded) -> UUID:
  return await add_finding(session, s, severity="warning", detail={"field": "moms_period"})


async def add_finding(session: AsyncSession, s: Seeded, **columns: Any) -> UUID:
  row = {"kind": "settings_mismatch", "key": KEY, "severity": "info", "subject_kind": "company", **columns}
  return await insert(session, "arkiv_findings", company_id=s.company_id, **row)


@asynccontextmanager
async def as_authenticated(session: AsyncSession) -> AsyncIterator[None]:
  """The role arkiv_findings_guard takes for a member, made for this transaction when the cluster has none."""
  if await scalar(session, "SELECT 1 FROM pg_roles WHERE rolname = 'authenticated'") is None:
    await session.execute(text("CREATE ROLE authenticated"))
  await session.execute(text("GRANT USAGE ON SCHEMA public TO authenticated"))
  await session.execute(text("GRANT SELECT, UPDATE ON arkiv_findings TO authenticated"))
  await session.execute(text("SET LOCAL ROLE authenticated"))
  try:
    yield
  finally:
    await session.execute(text("RESET ROLE"))


class TestArkivFindings:
  async def test_keeps_one_finding_per_key_and_company_and_shows_it_to_members_only(self, session: AsyncSession, s: Seeded, finding: UUID) -> None:
    async with refused(session, "arkiv_findings_company_id_key_key"):
      await add_finding(session, s)

    async def seen(user_id: UUID) -> list[tuple[str, str]]:
      async with company_scope(session, user_id, s.company_id):
        found = await session.execute(select(ArkivFinding.key, ArkivFinding.status).where(ArkivFinding.company_id == s.company_id))
        return [(key, str(status)) for key, status in found]

    assert await seen(s.user_id) == [(KEY, "open")]
    assert await seen(await insert_user(session)) == []

  async def test_lets_a_member_close_a_finding_with_a_resolution_and_nothing_else(self, session: AsyncSession, s: Seeded, finding: UUID) -> None:
    async def change(columns: str) -> None:
      await session.execute(text(f"UPDATE arkiv_findings SET {columns} WHERE id = :id"), {"id": finding})

    async with as_authenticated(session):
      async with refused(session, "may only close a finding"):
        await change("detail = '{}'")
      async with refused(session, "needs a resolution"):
        await change("status = 'resolved'")
      async with refused(session, "needs a resolution"):
        await change("status = 'resolved', resolution = 'gone'")
      await change("status = 'dismissed', resolution = 'dismissed', resolved_at = now()")
      async with refused(session, "already closed"):
        await change("status = 'resolved', resolution = 'applied'")
    assert await scalar(session, "SELECT status FROM arkiv_findings WHERE id = :id", id=finding) == "dismissed"

  async def test_close_finding_closes_an_open_finding_once_and_only_the_companys_own(self, session: AsyncSession, s: Seeded, finding: UUID) -> None:
    """The same case through the path a Fortknox member has."""
    other = await seed_company(session)

    async def close(by: Seeded, status: str, resolution: str) -> int:
      closed = await close_finding(session, by.company_id, str(finding), status=status, resolution=resolution, note=None, user_id=by.user_id)
      assert closed.error is None
      return len(closed.rows)

    assert await close(other, "dismissed", "dismissed") == 0
    assert await close(s, "dismissed", "dismissed") == 1
    assert await close(s, "resolved", "applied") == 0
    after = await rows(session, "SELECT status, resolution, resolved_by_user_id FROM arkiv_findings WHERE id = :id", id=finding)
    assert after == [{"status": "dismissed", "resolution": "dismissed", "resolved_by_user_id": s.user_id}]

  async def test_lets_the_service_reopen_and_close_findings_freely_and_knows_only_the_lints_kinds(
    self, session: AsyncSession, s: Seeded, finding: UUID
  ) -> None:
    for columns in (
      "status = 'dismissed', resolution = 'dismissed', resolved_at = now()",
      """status = 'open', resolution = NULL, resolved_at = NULL, detail = '{"field"\\: "moms_period", "proposed"\\: "yearly"}'""",
      "status = 'resolved', resolution = 'gone', resolved_at = now()",
    ):
      await session.execute(text(f"UPDATE arkiv_findings SET {columns} WHERE id = :id"), {"id": finding})
    after = await rows(session, "SELECT status, resolution, detail FROM arkiv_findings WHERE id = :id", id=finding)
    assert after == [{"status": "resolved", "resolution": "gone", "detail": {"field": "moms_period", "proposed": "yearly"}}]
    async with refused(session, "arkiv_findings_kind_check"):
      await add_finding(session, s, kind="made_up", key="x")


class TestArkivAutonomy:
  async def test_is_readable_by_members_one_row_per_company_and_schema(self, session: AsyncSession, s: Seeded) -> None:
    async def level(schema_type: str, level: int, audited: int, changed: int) -> None:
      await session.execute(
        text("INSERT INTO arkiv_autonomy (company_id, schema_type, level, audited, changed) VALUES (:c, :t, :l, :a, :n)"),
        {"c": s.company_id, "t": schema_type, "l": level, "a": audited, "n": changed},
      )

    await level("agreement.loan", 2, 40, 2)
    async with refused(session, "arkiv_autonomy_pkey"):
      await level("agreement.loan", 1, 1, 0)
    async with refused(session, "arkiv_autonomy_level_check"):
      await level("receipt", 4, 1, 0)
    async with refused(session, "arkiv_autonomy_changed_check"):
      await level("receipt", 0, 1, 2)

    async def seen(user_id: UUID) -> list[tuple[str, int]]:
      async with company_scope(session, user_id, s.company_id):
        found = await session.execute(select(ArkivAutonomy.schema_type, ArkivAutonomy.level).where(ArkivAutonomy.company_id == s.company_id))
        return [(schema_type, number) for schema_type, number in found]

    assert await seen(s.user_id) == [("agreement.loan", 2)]
    assert await seen(await insert_user(session)) == []


class TestAgreementsAfterPhase6:
  async def test_accepts_every_kind_of_the_taxonomy_and_gives_obligations_an_outgoing_direction_by_default(self, session: AsyncSession, s: Seeded) -> None:
    document_id = await insert_doc(session, s, file_name="forsakring.pdf", doc_type="agreement.insurance")
    agreement = await insert_agreement(session, s, document_id, kind="insurance", title="Försäkring P-1", currency="SEK")
    obligation = await insert(
      session, "agreement_obligations", company_id=s.company_id, agreement_id=agreement, kind="payment", due_on="2026-10-01", amount=3720, currency="SEK"
    )
    assert await scalar(session, "SELECT direction FROM agreement_obligations WHERE id = :id", id=obligation) == "out"
    async with refused(session, "agreement_obligations_direction_check"):
      await session.execute(text("UPDATE agreement_obligations SET direction = 'sideways' WHERE agreement_id = :a"), {"a": agreement})
    async with refused(session, "agreements_kind_check"):
      await session.execute(text("UPDATE agreements SET kind = 'barter' WHERE id = :a"), {"a": agreement})


class TestDocumentClassificationsAfterPhase6:
  async def test_carries_signals_and_a_content_hash(self, session: AsyncSession, s: Seeded) -> None:
    document_id = await insert_doc(session, s, file_name="kvitto.jpg", mime_type="image/jpeg")
    classification = await insert_classification(session, s, document_id, signals=["no_text_layer"], content_sha256="abc")
    found = await rows(session, "SELECT signals, content_sha256 FROM document_classifications WHERE id = :id", id=classification)
    assert found == [{"signals": ["no_text_layer"], "content_sha256": "abc"}]
