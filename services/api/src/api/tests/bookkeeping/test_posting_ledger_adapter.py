"""Port of src/lib/posting/__tests__/ledger-adapter.test.ts (9 cases): the ledger adapter passes the producer's
arguments to the engine as they are, with no event and no options the same arguments as the producer's own call."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.bookkeeping import engine, journal_entry_batch, storno_service
from api.bookkeeping.business_event_link import BusinessEventLink
from api.bookkeeping.posting_ledger_adapter import SQL_POSTING_DOORS, SqlPostingFunction, ledger_adapter
from api.bookkeeping.storno_service import CorrectionBusinessEvents

pytestmark = pytest.mark.asyncio

WHO: Any = ("sb", "c", "u")
INPUT: dict[str, Any] = {"description": "x", "lines": []}
LINK: BusinessEventLink = {"id": "ev-1", "role": "produced", "onFailure": "log"}
LINKS: CorrectionBusinessEvents = {
  "reversal": {"id": "ev-1", "role": "reversal", "onFailure": "log"},
  "correction": {"id": "ev-1", "role": "correction", "onFailure": "log"},
}


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Any:
  """Replace a posting function with a spy."""

  def spy(module: Any, name: str) -> AsyncMock:
    mock = AsyncMock(return_value={"id": name})
    assert callable(getattr(module, name))
    monkeypatch.setattr(module, name, mock)
    return mock

  return spy


class TestLedgerAdapter:
  async def test_calls_create_journal_entry_with_exactly_the_producers_six_arguments_when_there_is_nothing_to_add(self, door: Any) -> None:
    create = door(engine, "create_journal_entry")
    assert await ledger_adapter.create_journal_entry(*WHO, input_=INPUT, rubric_version="r1") == {"id": "create_journal_entry"}
    assert create.await_args.args == (*WHO, INPUT, None, "r1")
    assert create.await_args.kwargs == {}
    assert create.await_args.args[3] is INPUT

  async def test_adds_the_link_as_the_engine_option_beside_the_producers_own_options(self, door: Any) -> None:
    create = door(engine, "create_journal_entry")
    options = {"replayDimensions": True}
    await ledger_adapter.create_journal_entry(*WHO, input_=INPUT, commit_method="user_accept", options=options, business_event=LINK)
    assert create.await_args.args == (*WHO, INPUT, "user_accept", None, {"replayDimensions": True, "businessEvent": LINK})
    assert options == {"replayDimensions": True}
    await ledger_adapter.create_journal_entry(*WHO, input_=INPUT, options=options)
    assert create.await_args.args == (*WHO, INPUT, None, None, {"replayDimensions": True})

  async def test_drafts_with_exactly_the_producers_four_arguments_when_there_is_nothing_to_add_the_link_as_the_fifth(self, door: Any) -> None:
    draft = door(engine, "create_draft_entry")
    await ledger_adapter.create_draft_entry(*WHO, input_=INPUT)
    assert draft.await_args.args == (*WHO, INPUT)
    assert draft.await_args.args[3] is INPUT
    await ledger_adapter.create_draft_entry(*WHO, input_=INPUT, business_event=LINK)
    assert draft.await_args.args == (*WHO, INPUT, {"businessEvent": LINK})

  async def test_posts_a_set_with_exactly_the_producers_four_arguments_when_there_is_nothing_to_add_the_link_as_the_fifth(self, door: Any) -> None:
    create = door(journal_entry_batch, "create_journal_entries")
    inputs = [INPUT, INPUT]
    await ledger_adapter.create_journal_entries(*WHO, inputs=inputs)
    assert create.await_args.args == (*WHO, inputs)
    assert create.await_args.args[3] is inputs
    await ledger_adapter.create_journal_entries(*WHO, inputs=inputs, business_event=LINK)
    assert create.await_args.args == (*WHO, inputs, {"businessEvent": LINK})

  async def test_commits_with_only_the_arguments_the_producer_passed(self, door: Any) -> None:
    commit = door(engine, "commit_entry")
    await ledger_adapter.commit_entry(*WHO, entry_id="je-3")
    assert commit.await_args.args == (*WHO, "je-3")
    await ledger_adapter.commit_entry(*WHO, entry_id="je-3", commit_method="user_accept")
    assert commit.await_args.args == (*WHO, "je-3", "user_accept")
    await ledger_adapter.commit_entry(*WHO, entry_id="je-3", rubric_version="r1")
    assert commit.await_args.args == (*WHO, "je-3", None, "r1")

  async def test_reverses_with_the_same_rule(self, door: Any) -> None:
    reverse = door(engine, "reverse_entry")
    await ledger_adapter.reverse_entry(*WHO, entry_id="je-1")
    assert reverse.await_args.args == (*WHO, "je-1")
    await ledger_adapter.reverse_entry(*WHO, entry_id="je-1", reversal_date="2026-03-31")
    assert reverse.await_args.args == (*WHO, "je-1", "2026-03-31")
    await ledger_adapter.reverse_entry(*WHO, entry_id="je-1", options={"allowDeepChain": True}, business_event=LINK)
    assert reverse.await_args.args == (*WHO, "je-1", None, {"allowDeepChain": True, "businessEvent": LINK})

  async def test_corrects_with_exactly_the_producers_arguments_when_there_is_nothing_to_add_the_links_beside_its_options(self, door: Any) -> None:
    correct = door(storno_service, "correct_entry")
    lines: list[Any] = [{"account_number": "1930", "debit_amount": 1, "credit_amount": 0}]
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"lines": lines})
    assert correct.await_args.args == (*WHO, "je-1", lines)
    assert correct.await_args.kwargs == {}
    assert correct.await_args.args[4] is lines
    options = {"description": "Rättelse", "allow_deep_chain": True}
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"lines": lines, "options": options})
    assert correct.await_args.kwargs == options
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"lines": lines, "options": options}, business_events=LINKS)
    assert correct.await_args.args == (*WHO, "je-1", lines)
    assert correct.await_args.kwargs == {**options, "business_events": LINKS}
    assert "business_events" not in options

  async def test_moves_a_verifikat_to_another_date_through_recordate_entry_by_the_same_rule(self, door: Any) -> None:
    recordate, correct = door(storno_service, "recordate_entry"), door(storno_service, "correct_entry")
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"new_date": "2025-01-02"})
    assert recordate.await_args.args == (*WHO, "je-1", "2025-01-02")
    assert recordate.await_args.kwargs == {}
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"new_date": "2025-01-02", "options": {"allow_deep_chain": True}})
    assert recordate.await_args.kwargs == {"allow_deep_chain": True}
    await ledger_adapter.correct_entry(*WHO, entry_id="je-1", correction={"new_date": "2025-01-02"}, business_events=LINKS)
    assert recordate.await_args.args == (*WHO, "je-1", "2025-01-02")
    assert recordate.await_args.kwargs == {"business_events": LINKS}
    correct.assert_not_awaited()


LINK_IDS = {"ids": ["ev-1"], "mode": "shadow"}
SQL_CASES: list[tuple[SqlPostingFunction, str, list[Any]]] = [
  ("bulk_book_transactions", "commit_bulk_booking", [{"tx_ids": ["tx-1"], "existing_journal_entry_id": None, "new_entry": None}]),
  ("match_batch_allocate", "commit_match_batch_allocation", [{"transaction_id": "tx-1", "allocations": [], "business_events": LINK_IDS}]),
  ("link_invoice_to_voucher", "commit_invoice_voucher_link", [{"invoice_id": "i-1", "journal_entry_id": "je-1", "notes": None}]),
  (
    "link_supplier_invoice_to_voucher",
    "commit_supplier_invoice_voucher_link",
    [{"supplier_invoice_id": "s-1", "journal_entry_id": "je-1", "notes": None, "amount": 40}],
  ),
  ("create_expense_payout_batch", "commit_expense_payout_batch", [{"claim_ids": ["c-1"], "payout_date": "2026-06-10", "cash_account": "1930"}]),
  ("commit_opening_balance_replacement", "replace_opening_balance_entry", ["je-old", INPUT]),
  ("commit_opening_balance_replacement", "replace_opening_balance_entry", ["je-old", INPUT, {"businessEvents": LINK_IDS}]),
  ("commit_asset_depreciation", "commit_asset_depreciation", [{"id": "je-draft", "fiscal_period_id": "p"}, {"asset_id": "a-1"}]),
  ("commit_asset_disposal", "commit_asset_disposal", [None, {"asset_id": "a-1"}]),
  # The seven doors the TS cases leave out.
  *(
    (fn, name, [{"id": "je-draft"}, {"asset_id": "a-1"}])
    for fn, name in SQL_POSTING_DOORS.items()
    if fn
    in (
      "commit_asset_component_replacement",
      "commit_asset_value_adjustment",
      "commit_deferred_tax",
      "commit_contract_revenue",
      "commit_k3_transition",
      "commit_accrual_dissolution",
    )
  ),
  ("commit_accrual_installment", "commit_accrual_installment", [{"id": "je-draft"}, "inst-1"]),
  ("book_counterparty_setoff", "commit_counterparty_setoff", [{"setoff_id": "so-1"}]),
]


class TestCommitSqlPosting:
  @pytest.mark.parametrize(("fn", "wrapper", "args"), SQL_CASES)
  async def test_calls_the_engine_door_with_the_producers_arguments_the_same_objects_in_the_same_number(
    self, door: Any, fn: SqlPostingFunction, wrapper: str, args: list[Any]
  ) -> None:
    doors = {name: door(engine, name) for name in SQL_POSTING_DOORS.values()}
    assert await ledger_adapter.commit_sql_posting(*WHO, fn=fn, args=args) == {"id": wrapper}
    [call] = doors[wrapper].await_args_list
    assert call.kwargs == {}
    assert call.args == (*WHO, *args)
    assert all(passed is given for passed, given in zip(call.args[3:], args, strict=True))
    # No other door is called.
    assert [name for name, mock in doors.items() if mock.await_count] == [wrapper]

  async def test_every_function_has_a_case(self) -> None:
    assert {fn for fn, _, _ in SQL_CASES} == set(SQL_POSTING_DOORS)
