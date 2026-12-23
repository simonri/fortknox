"""Port of src/lib/posting/__tests__/port.test.ts: off changes nothing, shadow records and never blocks, strict stops
before anything is drafted (so before a voucher number), and the producer's input reaches the adapter as the same object.

The events are written to the real business_events and the refusals are the database's own; the adapter is a double, as
in the TS. The last class posts through the ledger adapter on real books.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import posting_port
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.posting_mode import PostingEventsMode
from api.bookkeeping.posting_port import BusinessEventInvalidError, PostingPort, build_row
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.observability.trace_context import run_with_trace
from api.settings import settings
from api.tests.bookkeeping.posting_port_doubles import FakeAdapter, accept_event_writes, events_of, refuse_event_writes
from api.tests.fixtures.pg import scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

TX = "22222222-2222-4222-8222-222222222222"
OP = "55555555-5555-4555-8555-555555555555"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
USER = "user-1"

INPUT: dict[str, Any] = {
  "fiscal_period_id": "period-1",
  "entry_date": "2026-03-14",
  "description": "Programvarulicens",
  "source_type": "bank_transaction",
  "source_id": TX,
  "lines": [
    {"account_number": "5420", "debit_amount": 1000, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 250, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 1250},
  ],
}
UNBALANCED = {**INPUT, "lines": [{"account_number": "5420", "debit_amount": 10, "credit_amount": 0}]}
EVENT: dict[str, Any] = {
  "kind": "bank.categorized",
  "category": "expense.software",
  "occurredOn": "2026-03-14",
  "subject": {"type": "transaction", "id": TX},
  "currency": "SEK",
  "amount": 1250,
  "amountSek": 1250,
  "taxAmounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 250}],
  "evidence": {"direction": "out", "link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OP}},
  "pendingOperationId": OP,
  "mappingVersion": "se.category-mapping@bank-proposals.1+abc",
}


@pytest_asyncio.fixture
async def company(session: AsyncSession) -> UUID:
  return (await seed_company(session)).company_id


@pytest.fixture
def adapter() -> FakeAdapter:
  return FakeAdapter()


def port(mode: PostingEventsMode, adapter: Any, ids: list[str] | None = None) -> PostingPort:
  queue = iter(ids) if ids is not None else None
  return PostingPort(adapter=adapter, mode=lambda: mode, new_id=lambda: next(queue) if queue else str(uuid4()))


def link(event_id: str, role: str = "produced", on_failure: Literal["log", "abort"] = "log") -> dict[str, str]:
  return {"id": event_id, "role": role, "onFailure": on_failure}


async def missing_table(session: AsyncSession) -> None:
  await session.execute(text("ALTER TABLE business_events RENAME TO business_events_before_the_migration"))


class TestPostJournalEntry:
  async def test_off_hands_the_producers_input_to_the_adapter_as_the_same_object_and_touches_nothing_else(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await port("off", adapter).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT, rubric_version="r1")
    assert await events_of(session, company) == []
    [call] = adapter.create_journal_entry.await_args_list
    assert call.args == (session, company, USER)
    assert call.kwargs["input_"] is INPUT
    assert call.kwargs["business_event"] is None
    assert call.kwargs["rubric_version"] == "r1"

  async def test_shadow_records_the_event_first_then_posts_with_the_link_log_on_failure(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event_id = str(uuid4())
    recorded_when_posting: list[Any] = []

    async def create(*_: Any, **__: Any) -> dict[str, Any]:
      recorded_when_posting.extend(await events_of(session, company))
      return {"id": "je-1"}

    adapter.create_journal_entry.side_effect = create
    await run_with_trace(
      TRACE_ID,
      lambda: run_with_actor(
        CommitActor(type="api_key", label="Bokföringsagent"),
        lambda: port("shadow", adapter, [event_id]).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT),
      ),
    )
    [row] = recorded_when_posting
    assert row.pop("created_at")
    assert row == {
      "id": event_id,
      "company_id": str(company),
      "kind": "bank.categorized",
      "category": "expense.software",
      "occurred_on": "2026-03-14",
      "subject_type": "transaction",
      "subject_id": TX,
      "party_type": None,
      "party_id": None,
      "currency": "SEK",
      "amount": 1250,
      "amount_sek": 1250,
      "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 250}],
      "evidence": {"direction": "out", "link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OP}},
      "receipt_id": None,
      "pending_operation_id": OP,
      "actor_type": "api_key",
      "actor_label": "Bokföringsagent",
      "mapping_version": "se.category-mapping@bank-proposals.1+abc",
      "jurisdiction": "SE",
      "idempotency_key": None,
      "trace_id": TRACE_ID,
    }
    kwargs = adapter.create_journal_entry.await_args.kwargs
    assert kwargs["input_"] is INPUT
    assert kwargs["business_event"] == link(event_id)

  async def test_shadow_an_event_recorded_outside_a_request_scope_carries_no_trace_id(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    await port("shadow", adapter).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    [row] = await events_of(session, company)
    assert row["trace_id"] is None

  async def test_shadow_a_failed_event_write_is_logged_and_the_posting_goes_ahead_without_a_link(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await refuse_event_writes(session, sqlstate="08006")
    with capture_logs() as logs:
      entry = await port("shadow", adapter).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert entry["id"] == "je-1"
    assert adapter.create_journal_entry.await_args.kwargs["business_event"] is None
    [line] = [entry for entry in logs if entry["log_level"] == "warning"]
    assert (line["kind"], line["pgCode"]) == ("bank.categorized", "08006")
    # The request's transaction is still usable after the refused write.
    assert await events_of(session, company) == []

  async def test_shadow_an_event_outside_the_closed_lists_is_logged_and_the_posting_goes_ahead(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await port("shadow", adapter).post_journal_entry(session, company, USER, event={**EVENT, "category": "expense.made_up"}, input_=INPUT)
    assert await events_of(session, company) == []
    adapter.create_journal_entry.assert_awaited_once()

  async def test_strict_a_failed_event_write_stops_the_posting_before_the_adapter_drafts_anything(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await refuse_event_writes(session)
    with pytest.raises(BookkeepingDatabaseError) as failure:
      await port("strict", adapter).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert (failure.value.operation, failure.value.pgCode) == ("record_business_event", "42501")
    assert str(failure.value) == 'Database operation "record_business_event" failed: business event record failed: business_events refused'
    assert adapter.called == []

  async def test_strict_an_invalid_event_stops_the_posting_and_the_link_carries_abort(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    event_id = str(uuid4())
    with pytest.raises(BusinessEventInvalidError, match="POSTING_EVENT_INVALID"):
      await port("strict", adapter).post_journal_entry(session, company, USER, event={**EVENT, "amount": -1250}, input_=INPUT)
    assert adapter.called == []
    await port("strict", adapter, [event_id]).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert adapter.create_journal_entry.await_args.kwargs["business_event"] == link(event_id, on_failure="abort")

  @pytest.mark.parametrize("mode", ["shadow", "strict"])
  async def test_a_missing_table_is_skipped_in_shadow_and_strict_alike(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter, mode: PostingEventsMode
  ) -> None:
    await missing_table(session)
    await port(mode, adapter).post_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert adapter.create_journal_entry.await_args.kwargs["business_event"] is None

  async def test_records_no_event_for_lines_the_engine_will_refuse_on_its_own_checks(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    both_sides = {**INPUT, "lines": [{"account_number": "1930", "debit_amount": 5, "credit_amount": 5}]}
    for refused in (UNBALANCED, both_sides):
      await port("strict", adapter).post_journal_entry(session, company, USER, event=EVENT, input_=refused)
      assert adapter.create_journal_entry.await_args.kwargs["input_"] is refused
    assert await events_of(session, company) == []

  async def test_a_retry_is_the_same_event_a_unique_violation_links_the_row_already_there(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event_id, keyed = str(uuid4()), {**EVENT, "idempotencyKey": "import:job-1"}
    linked = []
    for event in ({**EVENT, "id": event_id}, {**EVENT, "id": event_id}, keyed, keyed):
      await port("shadow", adapter).post_journal_entry(session, company, USER, event=event, input_=INPUT)
      linked.append(adapter.create_journal_entry.await_args.kwargs["business_event"]["id"])
    assert linked[:2] == [event_id, event_id]
    assert linked[2] == linked[3] != event_id
    assert [row["id"] for row in await events_of(session, company)] == [event_id, linked[2]]

  async def test_an_idempotency_key_answers_the_companys_own_event(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    other = (await seed_company(session)).company_id
    keyed = {**EVENT, "idempotencyKey": "import:job-1"}
    first = await port("strict", adapter).record_event(session, company, event=keyed)
    second = await port("strict", adapter).record_event(session, other, event=keyed)
    assert first != second
    assert await port("strict", adapter).record_event(session, other, event=keyed) == second

  async def test_reverses_through_the_adapter_with_the_reversal_role(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    event_id = str(uuid4())
    storno = {**EVENT, "kind": "ledger.storno"}
    options = {"allowDeepChain": True}
    await port("shadow", adapter, [event_id]).reverse_journal_entry(session, company, USER, entry_id="je-1", event=storno, options=options)
    kwargs = adapter.reverse_entry.await_args.kwargs
    assert (kwargs["entry_id"], kwargs["business_event"]) == ("je-1", link(event_id, "reversal"))
    assert kwargs["options"] is options
    await port("shadow", adapter, [str(uuid4())]).reverse_journal_entry(session, company, USER, entry_id="je-1", event=storno, role="correction")
    assert adapter.reverse_entry.await_args.kwargs["business_event"]["role"] == "correction"
    await port("off", adapter).reverse_journal_entry(session, company, USER, entry_id="je-1", event=EVENT)
    assert adapter.reverse_entry.await_args.kwargs["business_event"] is None


class TestDraftAndCommit:
  """A producer that drafts and commits itself."""

  async def test_off_drafts_and_commits_with_the_producers_arguments_and_writes_nothing_else(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    build = Mock(return_value=EVENT)
    await port("off", adapter).draft_journal_entry(session, company, USER, event=build, input_=INPUT)
    await port("off", adapter).commit_journal_entry(session, company, USER, entry_id="je-1")
    build.assert_not_called()
    assert await events_of(session, company) == []
    drafted = adapter.create_draft_entry.await_args.kwargs
    assert drafted["input_"] is INPUT
    assert drafted["business_event"] is None
    assert adapter.commit_entry.await_args.kwargs == {"entry_id": "je-1", "commit_method": None, "rubric_version": None}

  async def test_shadow_records_the_event_before_the_draft_links_it_and_the_commit_records_nothing_more(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event_id = str(uuid4())
    await port("shadow", adapter, [event_id]).draft_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert len(await events_of(session, company)) == 1
    assert adapter.create_draft_entry.await_args.kwargs["business_event"] == link(event_id)
    await port("shadow", adapter).commit_journal_entry(session, company, USER, entry_id="je-1")
    assert len(await events_of(session, company)) == 1

  async def test_shadow_drafts_through_a_refused_event_write_strict_stops_before_the_draft(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await refuse_event_writes(session)
    await port("shadow", adapter).draft_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    assert adapter.create_draft_entry.await_args.kwargs["business_event"] is None
    with pytest.raises(BookkeepingDatabaseError):
      await port("strict", adapter).draft_journal_entry(session, company, USER, event=EVENT, input_=INPUT)
    adapter.create_draft_entry.assert_awaited_once()


SET: list[dict[str, Any]] = [
  INPUT,
  {
    **INPUT,
    "description": "Arbetsgivaravgifter",
    "lines": [
      {"account_number": "7510", "debit_amount": 314.2, "credit_amount": 0},
      {"account_number": "2731", "debit_amount": 0, "credit_amount": 314.2},
    ],
  },
]


class TestPostJournalEntrySet:
  """A set of verifikat that is one business act."""

  async def test_off_hands_the_inputs_as_the_same_list_builds_no_event_and_writes_nothing_else(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    build = Mock(return_value=EVENT)
    posted = await port("off", adapter).post_journal_entry_set(session, company, USER, event=build, inputs=SET)
    assert [entry["id"] for entry in posted] == ["je-set-1", "je-set-2"]
    build.assert_not_called()
    assert await events_of(session, company) == []
    kwargs = adapter.create_journal_entries.await_args.kwargs
    assert kwargs["inputs"] is SET
    assert kwargs["business_event"] is None

  async def test_shadow_records_one_event_for_the_set_and_hands_its_link_to_the_adapter(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event_id = str(uuid4())
    await port("shadow", adapter, [event_id]).post_journal_entry_set(session, company, USER, event=EVENT, inputs=SET)
    assert len(await events_of(session, company)) == 1
    [call] = adapter.create_journal_entries.await_args_list
    assert call.kwargs["business_event"] == link(event_id)

  async def test_a_resumed_set_links_to_the_event_an_earlier_attempt_recorded(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    event = {**EVENT, "idempotencyKey": "payroll.salary_paid:salary_run:x"}
    first = await port("strict", adapter).record_event(session, company, event=event)
    assert first is not None
    await port("strict", adapter).post_journal_entry_set(session, company, USER, event=event, inputs=SET)
    assert adapter.create_journal_entries.await_args.kwargs["business_event"] == link(first, on_failure="abort")

  async def test_shadow_posts_the_set_through_a_refused_event_write_strict_stops_before_the_adapter_drafts_anything(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await refuse_event_writes(session)
    assert len(await port("shadow", adapter).post_journal_entry_set(session, company, USER, event=EVENT, inputs=SET)) == 2
    assert adapter.create_journal_entries.await_args.kwargs["business_event"] is None
    with pytest.raises(BookkeepingDatabaseError):
      await port("strict", adapter).post_journal_entry_set(session, company, USER, event=EVENT, inputs=SET)
    adapter.create_journal_entries.assert_awaited_once()

  async def test_an_empty_set_and_a_set_the_engine_will_refuse_record_no_event(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    refused = [INPUT, UNBALANCED]
    for inputs in ([], refused):
      await port("strict", adapter).post_journal_entry_set(session, company, USER, event=EVENT, inputs=inputs)
      assert adapter.create_journal_entries.await_args.kwargs["inputs"] is inputs
      assert adapter.create_journal_entries.await_args.kwargs["business_event"] is None
    assert await events_of(session, company) == []


class TestLazilyBuiltEvent:
  async def test_is_never_built_while_off_and_a_throwing_builder_is_a_shadow_failure_not_a_lost_posting(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    build = Mock(side_effect=RuntimeError("builder bug"))
    await port("off", adapter).post_journal_entry(session, company, USER, event=build, input_=INPUT)
    build.assert_not_called()
    entry = await port("shadow", adapter).post_journal_entry(session, company, USER, event=build, input_=INPUT)
    build.assert_called_once_with()
    assert entry["id"] == "je-1"
    assert adapter.create_journal_entry.await_args.kwargs["business_event"] is None
    with pytest.raises(RuntimeError, match="builder bug"):
      await port("strict", adapter).post_journal_entry(session, company, USER, event=build, input_=INPUT)
    assert adapter.create_journal_entry.await_count == 2


JOB = "66666666-6666-4666-8666-666666666666"
JOB_EVENT: dict[str, Any] = {
  "kind": "ledger.history_import",
  "occurredOn": "2026-10-18",
  "subject": {"type": "sie_import", "id": JOB},
  "evidence": {"link_basis": "import_carried_over", "file_hash": "a" * 64, "voucher_count": 4},
  "idempotencyKey": f"ledger.history_import:sie_import:{JOB}",
}


class TestRecordEvent:
  """An event linked to no verifikat, an import job's."""

  async def test_off_builds_nothing_writes_nothing_and_answers_none(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    build = Mock(return_value=JOB_EVENT)
    assert await port("off", adapter).record_event(session, company, event=build) is None
    build.assert_not_called()
    assert await events_of(session, company) == []
    assert adapter.called == []

  async def test_shadow_writes_the_one_event_and_answers_its_id_the_adapter_posts_nothing(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event_id = str(uuid4())
    assert await port("shadow", adapter, [event_id]).record_event(session, company, event=JOB_EVENT) == event_id
    [row] = await events_of(session, company)
    expected = {
      "id": event_id,
      "company_id": str(company),
      "kind": "ledger.history_import",
      "subject_type": "sie_import",
      "subject_id": JOB,
      "amount": None,
      "evidence": JOB_EVENT["evidence"],
      "idempotency_key": JOB_EVENT["idempotencyKey"],
    }
    assert {key: row[key] for key in expected} == expected
    assert adapter.called == []

  async def test_a_retried_job_answers_the_event_its_first_attempt_recorded(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    first = await port("shadow", adapter).record_event(session, company, event=JOB_EVENT)
    assert first is not None
    assert await port("strict", adapter).record_event(session, company, event=JOB_EVENT) == first

  async def test_shadow_answers_none_through_a_refused_write_strict_raises(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    await refuse_event_writes(session)
    assert await port("shadow", adapter).record_event(session, company, event=JOB_EVENT) is None
    with pytest.raises(BookkeepingDatabaseError):
      await port("strict", adapter).record_event(session, company, event=JOB_EVENT)
    await missing_table(session)
    assert await port("strict", adapter).record_event(session, company, event=JOB_EVENT) is None
    assert adapter.called == []

  async def test_names_the_actor_it_is_given_none_for_none_instead_of_the_surrounding_scope(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    event = {**JOB_EVENT, "idempotencyKey": None}

    async def record() -> None:
      await port("shadow", adapter).record_event(session, company, event=event, actor=CommitActor(type="api_key", label="SIE import: Byrån"))
      await port("shadow", adapter).record_event(session, company, event=event, actor=None)
      await port("shadow", adapter).record_event(session, company, event=event)

    await run_with_actor(CommitActor(type="cron", label="SIE worker"), record)
    assert [(row["actor_type"], row["actor_label"]) for row in await events_of(session, company)] == [
      ("api_key", "SIE import: Byrån"),
      (None, None),
      ("cron", "SIE worker"),
    ]


class TestRecordEventsForSql:
  """The events a SQL posting function links itself."""

  EVENTS = (EVENT, {**EVENT, "subject": {"type": "transaction", "id": OP}}, EVENT)

  @pytest.fixture
  def ids(self) -> list[str]:
    return [str(uuid4()) for _ in range(3)]

  async def test_off_builds_nothing_writes_nothing_and_answers_none(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    build = Mock(return_value=self.EVENTS)
    assert await port("off", adapter).record_events_for_sql(session, company, events=build) is None
    build.assert_not_called()
    assert await events_of(session, company) == []

  async def test_shadow_writes_every_event_answers_their_ids_in_the_given_order_and_the_mode(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter, ids: list[str]
  ) -> None:
    answer = await port("shadow", adapter, ids).record_events_for_sql(session, company, events=lambda: self.EVENTS)
    assert answer == {"ids": ids, "mode": "shadow"}
    assert [row["id"] for row in await events_of(session, company)] == ids

  async def test_strict_answers_its_mode(self, session: AsyncSession, company: UUID, adapter: FakeAdapter, ids: list[str]) -> None:
    async def build() -> list[dict[str, Any]]:
      return [EVENT]

    assert await port("strict", adapter, ids).record_events_for_sql(session, company, events=build) == {"ids": ids[:1], "mode": "strict"}

  async def test_shadow_a_refused_write_leaves_its_slot_none_nothing_recorded_at_all_answers_none(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter, ids: list[str]
  ) -> None:
    await refuse_event_writes(session, when=f"NEW.id = '{ids[1]}'")
    answer = await port("shadow", adapter, ids).record_events_for_sql(session, company, events=lambda: self.EVENTS)
    assert answer == {"ids": [ids[0], None, ids[2]], "mode": "shadow"}
    await refuse_event_writes(session)
    assert await port("shadow", adapter).record_events_for_sql(session, company, events=lambda: self.EVENTS) is None
    await missing_table(session)
    assert await port("strict", adapter).record_events_for_sql(session, company, events=lambda: self.EVENTS) is None

  async def test_strict_a_refused_write_raises_before_the_function_runs(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    await refuse_event_writes(session)
    with pytest.raises(BookkeepingDatabaseError):
      await port("strict", adapter).record_events_for_sql(session, company, events=lambda: self.EVENTS)

  async def test_a_builder_whose_read_fails_is_logged_under_shadow_and_raised_under_strict_no_events_answers_none(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    async def failing() -> list[dict[str, Any]]:
      await session.execute(text("SELECT 1 / 0"))
      return []

    assert await port("shadow", adapter).record_events_for_sql(session, company, events=failing) is None
    # The failed read did not take the request's transaction with it.
    assert await events_of(session, company) == []
    with pytest.raises(Exception, match="division by zero"):
      await port("strict", adapter).record_events_for_sql(session, company, events=failing)
    assert await port("strict", adapter).record_events_for_sql(session, company, events=list) is None
    assert await events_of(session, company) == []

  async def test_writes_a_long_list_and_keeps_the_order(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    many = [str(uuid4()) for _ in range(23)]
    answer = await port("shadow", adapter, many).record_events_for_sql(session, company, events=lambda: [EVENT] * 23)
    assert answer is not None
    assert answer["ids"] == many
    assert len(await events_of(session, company)) == 23


class TestCommitSqlPosting:
  LINK = {"ids": ["66666666-6666-4666-8666-000000000001", None], "mode": "shadow"}

  @pytest.mark.parametrize("mode", ["off", "shadow", "strict"])
  async def test_hands_the_adapter_the_producers_arguments_as_the_same_objects_and_records_nothing(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter, mode: PostingEventsMode
  ) -> None:
    args = [{"tx_ids": [TX], "existing_journal_entry_id": None, "new_entry": {"description": "Bankavgifter", "lines": []}, "business_events": self.LINK}]
    answer = await port(mode, adapter).commit_sql_posting(session, company, USER, fn="bulk_book_transactions", args=args)
    assert answer == {"ok": True}
    assert await events_of(session, company) == []
    [call] = adapter.commit_sql_posting.await_args_list
    assert call.args == (session, company, USER)
    assert call.kwargs["fn"] == "bulk_book_transactions"
    assert call.kwargs["args"] is args
    assert adapter.called == ["commit_sql_posting"]

  async def test_keeps_the_number_of_arguments_the_producer_passed(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    for args in (["je-old", INPUT], ["je-old", INPUT, {"businessEvents": self.LINK}]):
      await port("shadow", adapter).commit_sql_posting(session, company, USER, fn="commit_opening_balance_replacement", args=args)
      assert adapter.commit_sql_posting.await_args.kwargs["args"] == args


class TestCorrectJournalEntry:
  """A correction, two verifikat and two events."""

  ORIGINAL = "66666666-6666-4666-8666-666666666666"
  STORNO: dict[str, Any] = {
    "kind": "ledger.storno",
    "occurredOn": "2026-10-18",
    "subject": {"type": "journal_entry", "id": ORIGINAL},
    "evidence": {"link_basis": "user_created"},
  }
  CORRECTION: dict[str, Any] = {**STORNO, "kind": "ledger.correction"}

  async def test_off_builds_no_event_and_hands_the_storno_service_its_own_arguments_as_the_same_objects(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    storno, corrected = Mock(return_value=self.STORNO), Mock(return_value=self.CORRECTION)
    correction: Any = {"lines": INPUT["lines"], "options": {"description": "Rättelse", "allow_deep_chain": True}}
    result = await port("off", adapter).correct_journal_entry(
      session, company, USER, entry_id=self.ORIGINAL, storno_event=storno, correction_event=corrected, correction=correction
    )
    assert result["corrected"]["id"] == "je-correction"
    storno.assert_not_called()
    corrected.assert_not_called()
    assert await events_of(session, company) == []
    call = adapter.correct_entry.await_args
    assert call.args == (session, company, USER)
    assert call.kwargs["correction"] is correction
    assert (call.kwargs["entry_id"], call.kwargs["business_events"]) == (self.ORIGINAL, None)

  async def test_shadow_records_the_stornos_and_the_corrections_events_first_each_linked_by_its_own_role(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    ids = [str(uuid4()), str(uuid4())]
    await port("shadow", adapter, ids).correct_journal_entry(
      session,
      company,
      USER,
      entry_id=self.ORIGINAL,
      storno_event=self.STORNO,
      correction_event=lambda: self.CORRECTION,
      correction={"new_date": "2025-10-18"},
    )
    assert [row["kind"] for row in await events_of(session, company)] == ["ledger.storno", "ledger.correction"]
    assert adapter.correct_entry.await_args.kwargs["business_events"] == {"reversal": link(ids[0], "reversal"), "correction": link(ids[1], "correction")}

  async def test_shadow_corrects_through_a_refused_event_write_strict_stops_before_the_storno_service_writes_anything(
    self, session: AsyncSession, company: UUID, adapter: FakeAdapter
  ) -> None:
    await refuse_event_writes(session)
    correct: Any = {"entry_id": self.ORIGINAL, "storno_event": self.STORNO, "correction_event": self.CORRECTION, "correction": {"lines": INPUT["lines"]}}
    await port("shadow", adapter).correct_journal_entry(session, company, USER, **correct)
    assert adapter.correct_entry.await_args.kwargs["business_events"] is None
    with pytest.raises(BookkeepingDatabaseError):
      await port("strict", adapter).correct_journal_entry(session, company, USER, **correct)
    adapter.correct_entry.assert_awaited_once()

  async def test_records_no_event_for_lines_the_storno_service_refuses_on_its_own(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    await port("strict", adapter).correct_journal_entry(
      session,
      company,
      USER,
      entry_id=self.ORIGINAL,
      storno_event=self.STORNO,
      correction_event=self.CORRECTION,
      correction={"lines": [{"account_number": "1930", "debit_amount": 1, "credit_amount": 0}]},
    )
    assert await events_of(session, company) == []
    assert adapter.correct_entry.await_args.kwargs["business_events"] is None


class TestBuildRow:
  """What the port adds to the TS: ids and dates a producer read off a row are uuids and dates."""

  async def test_takes_a_rows_own_uuid_and_date_as_their_text(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    event = {**EVENT, "occurredOn": date(2026, 3, 14), "subject": {"type": "transaction", "id": UUID(TX)}, "amount": Decimal("1250.05")}
    await port("strict", adapter).record_event(session, company, event=event)
    [row] = await events_of(session, company)
    assert (row["occurred_on"], row["subject_id"], row["amount"]) == ("2026-03-14", TX, 1250.05)

  async def test_a_date_no_calendar_has_is_a_refused_write(self, session: AsyncSession, company: UUID, adapter: FakeAdapter) -> None:
    with pytest.raises(BookkeepingDatabaseError) as failure:
      await port("strict", adapter).record_event(session, company, event={**EVENT, "occurredOn": "2026-02-30"})
    assert failure.value.pgCode == "22008"

  async def test_cuts_an_actors_label_at_200(self) -> None:
    row = build_row(TX, EVENT, lambda: OP, CommitActor(type="api_key", label="x" * 300))
    assert row["actor_label"] == "x" * 200


class TestThroughTheLedger:
  """The producers' own port (POSTING_EVENTS from the settings, the ledger adapter) on real books."""

  async def test_shadow_links_the_event_to_the_verifikat_and_a_refusal_costs_no_voucher_number(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seed_company(session)
    await session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": str(s.user_id)})
    for number in ("6570", "1930"):
      await session.execute(
        text("""
          INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance)
          VALUES (:u, :c, :n, :n, left(:n, 1)::int, left(:n, 2), 'asset', 'debit') ON CONFLICT DO NOTHING
        """),
        {"u": s.user_id, "c": s.company_id, "n": number},
      )

    async def post() -> dict[str, Any]:
      return await posting_port.post_journal_entry(
        session,
        s.company_id,
        s.user_id,
        event={"kind": "ledger.manual", "occurredOn": "2026-03-14", "evidence": {"link_basis": "user_created"}},
        input_={
          "fiscal_period_id": str(s.fiscal_period_id),
          "entry_date": "2026-03-14",
          "description": "Bankavgift",
          "source_type": "manual",
          "lines": [
            {"account_number": "6570", "debit_amount": 100, "credit_amount": 0},
            {"account_number": "1930", "debit_amount": 0, "credit_amount": 100},
          ],
        },
      )

    numbers = []
    for mode in ("", "shadow", "strict"):
      monkeypatch.setattr(settings, "POSTING_EVENTS", mode)
      entry = await post()
      numbers.append(entry["voucher_number"])
      linked = await scalar(session, "SELECT count(*) FROM business_event_entries WHERE journal_entry_id = CAST(:e AS uuid)", e=str(entry["id"]))
      assert linked == (0 if mode == "" else 1), mode
    await refuse_event_writes(session)
    with pytest.raises(BookkeepingDatabaseError):
      await post()
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    numbers.append((await post())["voucher_number"])
    await accept_event_writes(session)
    assert numbers == [1, 2, 3, 4]
    assert len(await events_of(session, s.company_id)) == 2
