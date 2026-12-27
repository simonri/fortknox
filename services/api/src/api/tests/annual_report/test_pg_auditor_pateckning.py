"""Port of tests/pg/annual-report-auditor-pateckning.pg.test.ts (migration 20261030040401_annual_report_auditor_pateckning).

The profile takes the values the app writes and refuses anything else, so a value the iXBRL mapping does not know never reaches
a filing. The revisor's påteckning (opinion, revisionsbolag) is written onto the revisor's slot in the update that signs it, and
frozen with the signed row, so a signed or filed version keeps rendering the påteckning it was given (BFL 7 kap. 1 §). The
member's own session is the company scope (PLAN 4.2)."""

from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.annual_report.profile_service import upsert_annual_report_profile
from api.companies.scoping import company_scope
from api.tests.annual_report.versions import ReportVersions
from api.tests.fixtures.pg import refused, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIRM = "Revisionsbyrån AB"
OPINIONS = [
  "unmodified",
  "modified",
  "avstyrkt_rr_br",
  "avstyrkt_rr",
  "avstyrkt_br",
  "avstyrkt_rr_varken_br",
  "avstyrkt_br_varken_rr",
  "varken_rr_br",
  "varken_rr",
  "varken_br",
]


@pytest_asyncio.fixture
async def reported(session: AsyncSession) -> ReportVersions:
  return ReportVersions(session, await seed_company(session))


class TestProfileColumns:
  @staticmethod
  async def _answer(reported: ReportVersions, **answers: Any) -> tuple[str | None, str | None]:
    """What the member's save stores."""
    owner, session = reported.seeded, reported.session
    async with company_scope(session, owner.user_id, owner.company_id):
      await upsert_annual_report_profile(session, owner.company_id, owner.user_id, owner.fiscal_period_id, answers)
    stored = text("SELECT auditor_firm_name, auditor_opinion FROM annual_report_profiles WHERE company_id = :c")
    row = (await session.execute(stored, {"c": owner.company_id})).one()
    return row.auditor_firm_name, row.auditor_opinion

  @staticmethod
  async def _insert(reported: ReportVersions, column: str, value: str) -> None:
    """Past the model's enum, which already refuses an unknown opinion."""
    await reported.session.execute(
      text(f"INSERT INTO annual_report_profiles (company_id, fiscal_period_id, user_id, {column}) VALUES (:company_id, :fiscal_period_id, :user_id, :value)"),
      {**reported.owner, "value": value},
    )

  async def test_stores_every_opinion_the_app_knows_and_a_firm_name_through_the_members_session(self, reported: ReportVersions) -> None:
    for opinion in OPINIONS:
      assert await self._answer(reported, auditor_firm_name=FIRM, auditor_opinion=opinion) == (FIRM, opinion)

  async def test_keeps_both_columns_optional(self, reported: ReportVersions) -> None:
    assert await self._answer(reported) == (None, None)

  async def test_refuses_an_opinion_outside_the_list(self, reported: ReportVersions) -> None:
    async with refused(reported.session) as refusal:
      await self._insert(reported, "auditor_opinion", "clean")
    assert (refusal.sqlstate, refusal.constraint) == ("23514", "annual_report_profiles_auditor_opinion_check")

  async def test_refuses_a_blank_or_over_long_firm_name(self, reported: ReportVersions) -> None:
    for name in ("   ", "x" * 201):
      async with refused(reported.session) as refusal:
        await self._insert(reported, "auditor_firm_name", name)
      assert (refusal.sqlstate, refusal.constraint) == ("23514", "annual_report_profiles_auditor_firm_name_length")


async def _sign(reported: ReportVersions, slot_id: UUID, opinion: str | None = None, firm: str | None = None) -> None:
  """Paper evidence, with the påteckning in the same update."""
  await reported.session.execute(
    text("""
      UPDATE arsredovisning_signature_requests
      SET status = 'signed', signed_at = now(), signing_method = 'paper_original', evidence_reference = 'archive:A-1',
          evidence_recorded_by = :u, evidence_recorded_at = now(), pateckning_opinion = :opinion, pateckning_firm_name = :firm
      WHERE id = :id
    """),
    {"id": slot_id, "u": reported.seeded.user_id, "opinion": opinion, "firm": firm},
  )


async def test_only_a_signed_revisor_slot_carries_the_pateckning_always_with_the_opinion_and_then_frozen(reported: ReportVersions) -> None:
  session = reported.session
  version_id = await reported.add()
  board = await reported.slot(version_id)
  revisor = await reported.slot(version_id, "Auktoriserad revisor", "Rita Revisor")
  change = text("UPDATE arsredovisning_signature_requests SET pateckning_opinion = 'unmodified' WHERE id = :id")

  # A pending slot carries no påteckning.
  async with refused(session) as pending:
    await session.execute(change, {"id": revisor})
  assert (pending.sqlstate, pending.constraint) == ("23514", "arsredovisning_signature_requests_pateckning_check")

  # A board slot never carries one.
  async with refused(session) as on_the_board:
    await _sign(reported, board, "unmodified")
  assert (on_the_board.sqlstate, on_the_board.constraint) == ("23514", "arsredovisning_signature_requests_pateckning_check")
  await _sign(reported, board)

  # A revisor slot carries the opinion, never a firm alone, and only a known opinion.
  async with refused(session) as firm_alone:
    await _sign(reported, revisor, None, FIRM)
  assert (firm_alone.sqlstate, firm_alone.constraint) == ("23514", "arsredovisning_signature_requests_pateckning_check")
  async with refused(session) as unknown:
    await _sign(reported, revisor, "clean")
  assert (unknown.sqlstate, unknown.constraint) == ("23514", "arsredovisning_signature_requests_pateckning_opinion_check")
  await _sign(reported, revisor, "avstyrkt_br", FIRM)

  frozen = "SELECT pateckning_opinion || '/' || pateckning_firm_name FROM arsredovisning_signature_requests WHERE id = :id"
  assert await scalar(session, frozen, id=revisor) == f"avstyrkt_br/{FIRM}"
  assert await scalar(session, "SELECT status FROM annual_report_versions WHERE id = :id", id=version_id) == "signed"

  # Signed is final: the påteckning cannot be edited afterwards.
  async with refused(session, "(?i)cannot modify a signed signature request"):
    await session.execute(change, {"id": revisor})
