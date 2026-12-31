"""Port of tests/pg/arkiv-expectations.pg.test.ts (arkiv phase 9): a document_expected finding is a finding like the others,
one per key, closed with a resolution, and carries a note constrained to the three answers the product knows how to remember."""

import pytest
from api.tests.arkiv.conftest import insert
from api.tests.documents.conftest import row
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
class TestArkivFindingsDocumentExpected:
  async def test_accepts_the_new_kind_keeps_the_note_to_its_three_values_and_closes_with_a_note(self, session: AsyncSession) -> None:
    company_id = (await seed_company(session)).company_id
    subject = {"company_id": company_id, "severity": "info", "subject_kind": "company"}
    finding = await insert(
      session,
      "arkiv_findings",
      **subject,
      kind="document_expected",
      key="document_expected:loan",
      detail={"rule": "loan", "expected_type": "agreement.loan"},
    )
    assert await row(session, "SELECT status FROM arkiv_findings WHERE id = :id", id=finding) == {"status": "open"}

    async with refused(session, "arkiv_findings_resolution_note_check"):
      await session.execute(text("UPDATE arkiv_findings SET resolution_note = 'because' WHERE id = :id"), {"id": finding})

    await session.execute(
      text("UPDATE arkiv_findings SET status = 'dismissed', resolution = 'dismissed', resolution_note = 'not_applicable', resolved_at = now() WHERE id = :id"),
      {"id": finding},
    )
    after = await row(session, "SELECT status, resolution, resolution_note FROM arkiv_findings WHERE id = :id", id=finding)
    assert after == {"status": "dismissed", "resolution": "dismissed", "resolution_note": "not_applicable"}

    async with refused(session, "arkiv_findings_kind_check"):
      await insert(session, "arkiv_findings", **subject, kind="document_wished", key="x")
