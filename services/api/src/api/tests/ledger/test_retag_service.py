"""api.dimensions.retag_service at the f55bc8614 pin (ledger.delta.02): an empty code removes a dimension (crm#1313),
a dimension an active 'required' rule demands for the line's account is never taken off, and what a door says about
the lines left untagged (crm#1908). The describe/warning cases are those of src/lib/dimensions/__tests__/
retag-lock.test.ts ("what a door says about the lines left untagged"); the rest pins the head retag-service.ts.

The lock verdict (period_lock_verdict) is a PortStub of the bookkeeping module, so the retag_lines cases stand an open
verdict in for it: they test the rule check, not the lock check.
"""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.accounts.ops import LedgerOperationContext
from api.dimensions import retag_service
from api.dimensions.retag_service import (
  describe_retag_failure_group,
  dimensions_label,
  group_retag_failures,
  partial_retag_warning,
  required_dimension_removed_message,
  required_dimensions_removed,
  resulting_dimensions,
  retag_lines,
  retag_may_remove,
  retag_result,
)
from api.dimensions.rules import AccountDimensionRule
from api.models.user import User
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value, insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

REASON = "Rättelse av projektkod"
CLOSED = "Perioden är stängd."
REQUIRED_PROJEKT: AccountDimensionRule = {
  "account_number": "5010",
  "rule_type": "required",
  "sie_dim_no": "6",
  "dimension_name": "Projekt",
  "value_code": None,
}


class TestRemoval:
  def test_an_empty_code_takes_that_dimension_off_in_a_merge_and_keeps_the_others(self) -> None:
    assert resulting_dimensions({"1": "KS01", "6": "P001"}, {"6": ""}, "merge") == {"1": "KS01"}
    assert resulting_dimensions({"1": "KS01", "6": "P001"}, {"6": "  "}, "merge") == {"1": "KS01"}

  def test_an_empty_code_is_simply_absent_from_a_replace(self) -> None:
    assert resulting_dimensions({"1": "KS01", "6": "P001"}, {"1": "KS02", "6": ""}, "replace") == {"1": "KS02"}

  def test_a_replace_or_a_merge_with_an_empty_code_may_remove_a_plain_merge_may_not(self) -> None:
    assert retag_may_remove({"6": "P001"}, "replace") is True
    assert retag_may_remove({"6": ""}, "merge") is True
    assert retag_may_remove({"6": "P001"}, "merge") is False

  def test_names_a_removal_and_an_empty_bag(self) -> None:
    assert dimensions_label({"6": "", "1": "KS01"}) == "1=KS01, 6 tas bort"
    assert dimensions_label({}) == "inga dimensioner"


class TestRequiredDimensionsRemoved:
  def test_refuses_only_the_removal_of_a_required_dimension_the_line_carries(self) -> None:
    rules = [REQUIRED_PROJEKT, {**REQUIRED_PROJEKT, "rule_type": "default", "sie_dim_no": "1", "value_code": "KS01"}]
    assert required_dimensions_removed("5010", {"1": "KS01", "6": "P001"}, {}, rules) == [REQUIRED_PROJEKT]
    # Another account, a line that already lacked it, a line that keeps it: not this retag's doing.
    assert required_dimensions_removed("6110", {"6": "P001"}, {}, rules) == []
    assert required_dimensions_removed("5010", {"1": "KS01"}, {}, rules) == []
    assert required_dimensions_removed("5010", {"6": "P001"}, {"6": "P002"}, rules) == []
    assert required_dimensions_removed("5010", {"6": "P001"}, {}, None) == []

  def test_names_the_account_and_the_dimensions(self) -> None:
    removed = [REQUIRED_PROJEKT, {**REQUIRED_PROJEKT, "sie_dim_no": "1", "dimension_name": "Kostnadsställe"}]
    assert required_dimension_removed_message("5010", removed) == "Konto 5010 kräver Projekt, Kostnadsställe: dimensionen kan inte tas bort från raden."


class TestWhatADoorSaysAboutTheLinesLeftUntagged:
  failed: list[Any] = [
    {"line_id": "l1", "error": CLOSED, "reason": "period_closed", "entry_date": "2025-12-20"},
    {"line_id": "l2", "error": CLOSED, "reason": "period_closed", "entry_date": "2025-11-03"},
    {"line_id": "l3", "error": "Verifikationsraden hittades inte.", "reason": "line_not_found"},
  ]

  def test_writes_a_group_as_one_sentence_for_a_person(self) -> None:
    group, missing = group_retag_failures(self.failed)
    assert describe_retag_failure_group(group) == f"2 rader (2025-11-03 till 2025-12-20): {CLOSED}"
    assert describe_retag_failure_group(missing) == "1 rad: Verifikationsraden hittades inte."
    assert describe_retag_failure_group({**group, "lines": 1, "date_from": "2025-12-20"}) == f"1 rad (2025-12-20): {CLOSED}"

  def test_warns_in_so_many_words_when_lines_were_left_and_not_at_all_when_none_were(self) -> None:
    assert partial_retag_warning(retag_result(3, 0, [])) is None
    assert partial_retag_warning(retag_result(2, 1, self.failed)) == (
      "PARTIAL: 3 of 6 lines were NOT tagged (2 period_closed, 2025-11-03 to 2025-12-20; 1 line_not_found). "
      + "2 were tagged and 1 already carried the tags. "
      + "failed_by_reason gives the reason per group: tell the user which lines were left and why."
    )
    one_day = [{**self.failed[0]}]
    assert "(1 period_closed, 2025-12-20)" in (partial_retag_warning(retag_result(0, 1, one_day)) or "")


@pytest.mark.asyncio
class TestRetagLinesRequiredRule:
  @pytest.fixture(autouse=True)
  def _open_periods(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retag_service, "retag_block_of", lambda _locks, _line: None)

  async def setup_lines(self, session: AsyncSession, company: UUID, user: User, *, required: bool) -> tuple[UUID, UUID]:
    kst = await insert_dimension(session, company, 1, "Kostnadsställe", is_system=True)
    projekt = await insert_dimension(session, company, 6, "Projekt", is_system=True, resets_annually=False)
    await insert_dimension_value(session, company, kst, "KS01")
    await insert_dimension_value(session, company, projekt, "P001")
    if required:
      await session.execute(
        text("INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type) VALUES (:c, '5010', :d, 'required')"),
        {"c": company, "d": projekt},
      )
    period = await insert_period(session, company, user.id)
    _, (cost_line, bank_line) = await insert_entry(
      session, company, user.id, period, [("5010", 100, 0, {"1": "KS01", "6": "P001"}), ("1930", 0, 100, {"1": "KS01", "6": "P001"})]
    )
    return cost_line, bank_line

  def context(self, session: AsyncSession, company: UUID, user: User) -> LedgerOperationContext:
    return LedgerOperationContext(session=session, company_id=company, log=structlog.get_logger("test"), user_id=user.id)

  async def bag(self, session: AsyncSession, line_id: UUID) -> dict[str, str]:
    return (await session.execute(text("SELECT dimensions FROM journal_entry_lines WHERE id = :id"), {"id": line_id})).scalar_one()

  async def test_a_merge_with_an_empty_code_takes_that_dimension_off_and_keeps_the_others(self, session: AsyncSession, company: UUID, user: User) -> None:
    cost_line, _ = await self.setup_lines(session, company, user, required=False)
    outcome = await retag_lines(self.context(session, company, user), [str(cost_line)], {"6": ""}, "merge", REASON)
    assert outcome.ok is True
    assert (outcome.data["outcome"], outcome.data["retagged"]) == ("complete", 1)
    assert await self.bag(session, cost_line) == {"1": "KS01"}

  async def test_never_takes_a_required_dimension_off_and_says_so_in_the_preview_and_at_commit(self, session: AsyncSession, company: UUID, user: User) -> None:
    cost_line, bank_line = await self.setup_lines(session, company, user, required=True)
    ids = [str(cost_line), str(bank_line)]
    message = "Konto 5010 kräver Projekt: dimensionen kan inte tas bort från raden."

    dry = await retag_lines(self.context(session, company, user), ids, {"6": ""}, "merge", REASON, dry_run=True)
    assert dry.preview is not None
    assert dry.preview["taggable_lines"] == 1
    assert [(f["line_id"], f["reason"], f["error"]) for f in dry.preview["refused_lines"]] == [(str(cost_line), "required_dimension", message)]
    assert (dry.preview["blocked_lines"], dry.preview["blocked_by_reason"]) == ([], [])
    assert "blocked" not in dry.preview["lines"][0]

    outcome = await retag_lines(self.context(session, company, user), ids, {"6": ""}, "merge", REASON)
    assert outcome.data["outcome"] == "partial"
    assert outcome.data["retagged"] == 1
    assert [(f["line_id"], f["reason"]) for f in outcome.data["failed"]] == [(str(cost_line), "required_dimension")]
    assert outcome.data["failed_by_reason"] == [
      {"reason": "required_dimension", "lines": 1, "message": message, "date_from": "2026-03-01", "date_to": "2026-03-01"}
    ]
    assert await self.bag(session, cost_line) == {"1": "KS01", "6": "P001"}
    assert await self.bag(session, bank_line) == {"1": "KS01"}

  async def test_a_plain_merge_never_reads_the_rules(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    cost_line, _ = await self.setup_lines(session, company, user, required=True)

    async def unread(*_args: Any) -> None:
      raise AssertionError("a plain merge cannot remove a dimension")

    monkeypatch.setattr(retag_service, "fetch_active_dimension_rules", unread)
    outcome = await retag_lines(self.context(session, company, user), [str(cost_line)], {"6": "P001"}, "merge", REASON)
    assert outcome.data["outcome"] == "complete"
