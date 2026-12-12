"""Port of src/lib/rules/__tests__/track-record.test.ts (6 cases, 5 ported): trackRecordFrom over suggestion rows, and
readRuleTrackRecord against real suggestion_log and categorization_templates rows. 'answers the counts without a
version before the column exists' (42703) is not ported: Fortknox's schema has the version column from its baseline,
so the fallback it covers is not ported either."""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.rule_track_record import TRACK_RECORD_WINDOW, read_rule_track_record, track_record_from
from api.models.user import User
from api.tests.bookkeeping.test_rules_routes import decision, rule
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

RULE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"


def top(rule_id: str, matches_final: bool, template_version: int | None = None) -> dict[str, Any]:
  """The first suggestion of a decided bank line, as suggestion_log keeps it."""
  suggestion: dict[str, Any] = {"source": "counterparty_template", "source_id": f"counterparty:{rule_id}", "rank": 0, "matches_final": matches_final}
  if template_version is not None:
    suggestion["evidence"] = {"seen_count": 4, "template_version": template_version}
  return {"top": suggestion}


class TestTrackRecordFrom:
  def test_counts_the_decided_lines_the_rule_proposed_first_and_those_booked_as_it_proposed(self) -> None:
    rows = [top(RULE, True), top(RULE, True), top(RULE, False), top(OTHER, True), {"top": None}, {"top": "x"}]
    assert track_record_from(rows, RULE, None) == {"decided": 3, "as_proposed": 2, "version": None, "current": None, "capped": False}

  def test_counts_the_current_version_from_the_version_each_suggestion_recorded(self) -> None:
    rows = [top(RULE, True, 3), top(RULE, False, 3), top(RULE, True, 2), top(RULE, True)]
    assert track_record_from(rows, RULE, 3) == {
      "decided": 4,
      "as_proposed": 3,
      "version": 3,
      "current": {"decided": 2, "as_proposed": 1},
      "capped": False,
    }

  def test_a_rule_never_proposed_first_has_no_decisions(self) -> None:
    assert track_record_from([top(OTHER, True)], RULE, 1) == {
      "decided": 0,
      "as_proposed": 0,
      "version": 1,
      "current": {"decided": 0, "as_proposed": 0},
      "capped": False,
    }


class TestReadRuleTrackRecord:
  @pytest.mark.asyncio
  async def test_reads_the_companys_decided_bank_lines_whose_first_suggestion_is_the_rule(self, session: AsyncSession, user: User, company: UUID) -> None:
    rule_id = str(await rule(session, company, user))
    await session.execute(text("UPDATE categorization_templates SET debit_account = '6541' WHERE id = CAST(:id AS uuid)"), {"id": rule_id})
    await decision(session, company, user, top(rule_id, True, 2)["top"])
    await decision(session, company, user, top(rule_id, False, 1)["top"])
    # Not decisions about the rule: a dismissed line, another rule's first suggestion.
    await decision(session, company, user, top(rule_id, True, 2)["top"], outcome="dismissed")
    await decision(session, company, user, top(OTHER, True, 2)["top"])

    record = await read_rule_track_record(session, company, rule_id)

    assert record == {"decided": 2, "as_proposed": 1, "version": 2, "current": {"decided": 1, "as_proposed": 1}, "capped": False}
    assert TRACK_RECORD_WINDOW == 500

  @pytest.mark.asyncio
  async def test_throws_when_the_decisions_cannot_be_read(self, session: AsyncSession, user: User, company: UUID) -> None:
    rule_id = str(await rule(session, company, user))
    await session.execute(text("CREATE TEMP TABLE suggestion_log (company_id uuid) ON COMMIT DROP"))
    with pytest.raises(DBAPIError):
      await read_rule_track_record(session, company, rule_id)
