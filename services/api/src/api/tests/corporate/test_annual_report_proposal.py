"""Port of src/lib/bolaget/meetings/__tests__/annual-report-proposal.test.ts (3): the årsstämma template reads the board's proposal
from the narrative while no årsredovisning version exists. The editor stores no text while it shows the generated sentence, and an older
save stored the no-dividend sentence beside a dividend: neither may reach the minutes as a contradiction."""

import json
from typing import Any

import pytest
from api.corporate.disposition_sentence import NO_DIVIDEND_DISPOSITION_TEXT
from api.corporate.meetings.template import AnnualReportProposal, load_annual_report_proposal
from api.tests.fixtures.pg import Seeded, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _narrative(session: AsyncSession, seeded: Seeded, disposition: str | None, dividend: int) -> None:
  sql = "INSERT INTO arsredovisning_narratives (company_id, fiscal_period_id, resultatdisposition, proposed_dividend) VALUES (:c, :p, :t, :d)"
  await session.execute(text(sql), {"c": seeded.company_id, "p": seeded.fiscal_period_id, "t": disposition, "d": dividend})


async def _version(session: AsyncSession, seeded: Seeded, number: int, report: dict[str, Any], status: str = "draft") -> None:
  sql = """INSERT INTO annual_report_versions
    (company_id, fiscal_period_id, version_number, schema_version, framework, status, finalized_at, report_data, content_hash)
    VALUES (:c, :p, :n, '1', 'k2', :s, CASE WHEN :s <> 'draft' THEN now() END, CAST(:r AS jsonb), :h)"""
  params = {"c": seeded.company_id, "p": seeded.fiscal_period_id, "n": number, "s": status, "r": json.dumps(report), "h": f"{number:064d}"}
  await session.execute(text(sql), params)


async def _proposal(session: AsyncSession, seeded: Seeded) -> AnnualReportProposal | None:
  return await load_annual_report_proposal(session, seeded.company_id, str(seeded.fiscal_period_id))


class TestTheProposalBeforeAnyVersion:
  async def test_is_the_board_text_as_written(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _narrative(session, seeded, "Vinsten balanseras.", 50_000)
    assert await _proposal(session, seeded) == {
      "version_id": None,
      "resultatdisposition": "Vinsten balanseras.",
      "proposed_dividend": 50_000,
      "amounts": None,
    }

  async def test_is_the_no_dividend_sentence_without_a_dividend_also_when_none_is_stored(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await _proposal(session, seeded) is None
    await _narrative(session, seeded, None, 0)
    proposal = await _proposal(session, seeded)
    assert proposal is not None
    assert proposal["resultatdisposition"] == NO_DIVIDEND_DISPOSITION_TEXT

  async def test_never_says_the_result_is_carried_forward_beside_a_dividend(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _narrative(session, seeded, NO_DIVIDEND_DISPOSITION_TEXT, 50_000)
    proposal = await _proposal(session, seeded)
    assert proposal is not None
    assert proposal["resultatdisposition"] is None


async def test_the_latest_version_not_superseded_wins_over_the_narrative(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await _narrative(session, seeded, "Narrativets text.", 1)
  amounts = {"total": 100_000.5, "carried_forward": 60_000.5}
  board = {"resultatdisposition": "Styrelsens text.", "proposed_dividend": 40_000, "resultatdisposition_amounts": amounts}
  await _version(session, seeded, 1, {"forvaltningsberattelse": {"resultatdisposition": "Äldre."}})
  await _version(session, seeded, 2, {"forvaltningsberattelse": board})
  await _version(session, seeded, 3, {"forvaltningsberattelse": {"resultatdisposition": "Ersatt."}}, "superseded")
  proposal = await _proposal(session, seeded)
  assert proposal is not None
  assert proposal["version_id"] is not None
  assert (proposal["resultatdisposition"], proposal["proposed_dividend"]) == ("Styrelsens text.", 40_000)
  assert proposal["amounts"] is not None
  assert {key: float(value) for key, value in proposal["amounts"].items()} == amounts  # type: ignore[arg-type]


async def test_a_version_with_an_empty_forvaltningsberattelse_still_wins_over_the_narrative(session: AsyncSession) -> None:
  seeded = await seed_company(session)
  await _narrative(session, seeded, "Narrativets text.", 50_000)
  await _version(session, seeded, 1, {"forvaltningsberattelse": {}})
  proposal = await _proposal(session, seeded)
  assert proposal is not None
  assert proposal["version_id"] is not None
  assert (proposal["resultatdisposition"], proposal["proposed_dividend"], proposal["amounts"]) == (None, 0, None)
