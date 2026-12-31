"""Port of src/extensions/general/whatsapp-inbox/__tests__/sweep.test.ts, on Postgres. The worker and the ack are faked, as the TS mocked
them; Meta's media lookup answers from the harness."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.documents.repository import Fetched
from api.tests.channels.whatsapp_harness import PHONE, Linked, ago, context_of, inbox_item, question_events, received
from api.whatsapp import burst, process_inbound, repository, sweep
from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY
from api.whatsapp.graph_api import MediaNotFound
from api.whatsapp.messages import Template
from api.whatsapp.process_inbound import ProcessOutcome
from api.whatsapp.sweep import SweepSummary, run_sweep
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

UNREADABLE = Fetched(rows=[], error={"message": "canceling statement due to statement timeout"})


class Worker:
  """What the sweep handed to the worker, and what the worker answers."""

  def __init__(self, linked: Linked, patch: pytest.MonkeyPatch) -> None:
    self.linked, self.patch = linked, patch
    self.processed: list[UUID] = []
    self.acked: list[UUID] = []
    self.on_process: Callable[[], None] = lambda: None
    patch.setattr(process_inbound, "process_inbound_message", self._process)
    patch.setattr(burst, "finalize_burst", self._finalize)

  async def _process(self, _session: Any, message_id: UUID) -> ProcessOutcome:
    self.processed.append(message_id)
    self.on_process()
    [row] = await self.linked.chat.rows("whatsapp_messages", f"id = '{message_id}'")
    assert row["processing_status"] == "received"
    return ProcessOutcome("media_processed", row["conversation_id"])

  async def _finalize(self, _session: Any, conversation_id: UUID) -> None:
    self.acked.append(conversation_id)

  async def sweep(self, **opts: Any) -> SweepSummary:
    return await run_sweep(self.linked.chat.session, **opts)

  def unreadable(self, *reads: str) -> None:
    async def fail(*_: Any, **__: Any) -> Fetched:
      return UNREADABLE

    for read in reads:
      self.patch.setattr(repository, read, fail)


@pytest_asyncio.fixture
async def worker(linked: Linked, monkeypatch: pytest.MonkeyPatch) -> Worker:
  return Worker(linked, monkeypatch)


async def stuck(linked: Linked, conversation: UUID, *, minutes: float, **over: Any) -> UUID:
  at = ago(minutes=minutes)
  row = {"message_type": "image", "media_id": "media-1", "wamid": f"wamid.{uuid4()}", "attempts": 1, "created_at": at, "updated_at": at}
  return await received(linked, conversation, **{**row, **over})


async def status_of(linked: Linked, message: UUID) -> tuple[str, str | None]:
  [row] = await linked.chat.rows("whatsapp_messages", f"id = '{message}'")
  return row["processing_status"], row["error_message"]


def question(kind: str, hours: float, item: UUID | None = None, **over: Any) -> dict[str, Any]:
  return {"type": kind, "inbox_item_id": str(item) if item else None, "asked_at": ago(hours=hours).isoformat(), **over}


class TestRunSweep:
  async def test_re_claims_stuck_received_rows_errors_out_max_attempts_rows_and_finalizes_touched_bursts(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    fresh = await stuck(linked, conversation, minutes=3)
    dead = await stuck(linked, conversation, minutes=2, attempts=3)
    await stuck(linked, conversation, minutes=0.5)
    for minutes in (60, 120, 25 * 60):
      sent = {"direction": "outbound", "message_type": "text", "processing_status": "done", "delivery_status": "failed"}
      await linked.chat.insert("whatsapp_messages", **sent, created_at=ago(minutes=minutes))

    summary = await worker.sweep()

    assert (worker.processed, worker.acked) == ([fresh], [conversation])
    assert (summary["reclaimedReceived"], summary["erroredMaxAttempts"], summary["finalizedAcks"], summary["outboundFailed24h"]) == (1, 1, 1, 2)
    assert await status_of(linked, dead) == ("error", "Max attempts exceeded")
    # The sender hears of the file that was given up.
    assert [(message.to, message.template) for message in linked.chat.sent] == [(PHONE, Template.M18_ERROR)]

  async def test_resets_stuck_processing_rows_back_to_received_before_re_running_them(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    crashed = await stuck(linked, conversation, minutes=6, processing_status="processing")
    live = await stuck(linked, conversation, minutes=4, processing_status="processing")
    summary = await worker.sweep()
    # The fake worker asserts that it was handed a 'received' row.
    assert (worker.processed, summary["reclaimedProcessing"]) == ([crashed], 1)
    assert await status_of(linked, live) == ("processing", None)

  async def test_claims_stale_pending_ack_conversations_through_the_ack(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    await linked.chat.session.execute(text("UPDATE whatsapp_conversations SET pending_ack = true, debounce_until = :at"), {"at": ago(minutes=2)})
    await worker.sweep()
    assert worker.acked == [conversation]

  async def test_rearms_the_ack_of_a_dead_claimant_but_not_of_a_live_one(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    await stuck(linked, conversation, minutes=5, processing_status="done", inbox_item_id=await inbox_item(linked))
    await worker.sweep()
    # Its claim moved updated_at just now: a second ack must not go out under it.
    assert (await linked.conversation_row())["pending_ack"] is False
    session = linked.chat.session
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE whatsapp_conversations SET updated_at = :at"), {"at": ago(minutes=5)})
    await session.execute(text("SET LOCAL session_replication_role = DEFAULT"))
    await worker.sweep()
    row = await linked.conversation_row()
    assert (row["pending_ack"], row["debounce_until"] <= datetime.now(UTC)) == (True, True)

  async def test_expires_a_48h_old_question_item_moved_to_app_conversation_idle_nothing_sent(self, linked: Linked, worker: Worker) -> None:
    asked = {"type": "representation", "asked_at": ago(hours=49).isoformat(), "status": "open"}
    item = await inbox_item(linked, channel_context={"channel": "whatsapp", "pending_question": asked})
    queued = await inbox_item(linked)
    context = {
      "pending_question": question("representation", 49, item),
      "recent_questions": [{**question("representation", 49, item), "status": "open"}],
      "question_queue": [{"type": "context", "inbox_item_id": str(queued)}],
    }
    await linked.conversation("awaiting_representation", context)

    summary = await worker.sweep()

    assert summary["expiredQuestions"] == 1
    assert (await context_of(linked, item))["pending_question"] == {**asked, "status": "moved_to_app"}
    waiting = (await context_of(linked, queued))["pending_question"]
    assert (waiting["type"], waiting["status"]) == ("context", "moved_to_app")
    assert await question_events(linked) == [("ChannelQuestionExpired", str(item))]
    row = await linked.conversation_row()
    assert (row["state"], row["context"]) == ("idle", {"recent_questions": [{**context["recent_questions"][0], "status": "moved_to_app"}]})
    # A silent hand-off: the service window is long gone.
    assert (worker.acked, linked.chat.sent) == ([], [])

  async def test_leaves_a_question_inside_its_48_hours_open(self, linked: Linked, worker: Worker) -> None:
    context = {"pending_question": question("representation", 47, uuid4())}
    await linked.conversation("awaiting_representation", context)
    assert (await worker.sweep())["expiredQuestions"] == 0
    row = await linked.conversation_row()
    assert (row["state"], row["context"]) == ("awaiting_representation", context)

  async def test_expires_an_abandoned_company_question_parked_rows_get_the_expired_marker(self, linked: Linked, worker: Worker) -> None:
    [parked] = await linked.asked(parked=1)
    session = linked.chat.session
    await session.execute(text("UPDATE whatsapp_messages SET created_at = :at"), {"at": ago(days=31)})
    abandoned = {"company_options": linked.options(), "pending_question": question("company", 49)}
    await linked.written_elsewhere(abandoned)
    await worker.sweep()
    assert await status_of(linked, parked) == ("skipped", COMPANY_CHOICE_EXPIRED)
    row = await linked.conversation_row()
    assert (row["state"], "company_options" in row["context"]) == ("idle", False)

  async def test_clears_expired_8h_company_pins(self, linked: Linked, worker: Worker) -> None:
    await linked.conversation(context={"pin_expires_at": ago(seconds=1).isoformat(), "pin_source": "button"}, company_id=linked.companies[0])
    assert (await worker.sweep())["clearedPins"] == 1
    row = await linked.conversation_row()
    assert (row["company_id"], row["context"]) == (None, {})

  async def test_leaves_a_live_company_pin(self, linked: Linked, worker: Worker) -> None:
    await linked.conversation(context={"pin_expires_at": ago(hours=-1).isoformat(), "pin_source": "button"}, company_id=linked.companies[0])
    assert (await worker.sweep())["clearedPins"] == 0
    assert (await linked.conversation_row())["company_id"] == linked.companies[0]


class TestOrphanedParkedRows:
  async def test_re_opens_parked_rows_whose_conversation_has_no_open_company_question_and_processes_them(self, linked: Linked, worker: Worker) -> None:
    parked = await linked.asked(state="idle", parked=2)
    await linked.written_elsewhere({})
    summary = await worker.sweep()
    assert (worker.processed, summary["reopenedOrphans"]) == (parked, 2)
    assert linked.chat.looked_up == ["media-1", "media-2"]

  async def test_leaves_a_row_that_was_parked_a_moment_ago(self, linked: Linked, worker: Worker) -> None:
    await stuck(linked, await linked.conversation(), minutes=1, processing_status="skipped", error_message=STAGED_AWAITING_COMPANY)
    assert (await worker.sweep())["reopenedOrphans"] == 0
    assert (worker.processed, linked.chat.looked_up) == ([], [])

  async def test_stamps_a_refused_file_expired_instead_of_re_opening_it_and_stays_silent(self, linked: Linked, worker: Worker) -> None:
    refused, unknown = await linked.asked(state="idle", parked=2)
    await linked.written_elsewhere({})
    linked.chat.media = {
      "media-1": MediaNotFound(status=400, message="Media lookup failed (400)"),
      "media-2": MediaNotFound(status=500, message="Media lookup failed (500)"),
    }
    summary = await worker.sweep()
    # The 400 row is terminal, the 500 row waits.
    assert (summary["reopenedOrphans"], worker.processed, linked.chat.sent) == (0, [], [])
    assert await status_of(linked, refused) == ("skipped", COMPANY_CHOICE_EXPIRED)
    assert await status_of(linked, unknown) == ("skipped", STAGED_AWAITING_COMPANY)

  async def test_is_a_no_op_when_every_parked_row_still_has_its_question_open(self, linked: Linked, worker: Worker) -> None:
    [parked] = await linked.asked(parked=1)
    assert (await worker.sweep())["reopenedOrphans"] == 0
    assert (worker.processed, linked.chat.looked_up) == ([], [])
    assert await status_of(linked, parked) == ("skipped", STAGED_AWAITING_COMPANY)


class TestRunDeadline:
  async def test_starts_no_message_at_or_after_the_deadline_and_counts_what_it_left(self, linked: Linked, worker: Worker) -> None:
    clock = {"now": 1_000_000}
    worker.patch.setattr(sweep, "_now_ms", lambda: clock["now"])
    # Every message takes 90 s: they start at 0, 90 and 180 s, and the fourth would start at 270 s.
    worker.on_process = lambda: clock.update(now=clock["now"] + 90_000)
    conversation = await linked.conversation()
    messages = [await stuck(linked, conversation, minutes=10 - n) for n in range(4)]
    waiting = await stuck(linked, conversation, minutes=9, processing_status="processing")

    summary = await worker.sweep(deadline_at=1_200_000)

    assert (worker.processed, worker.acked, summary["reclaimedReceived"], summary["reclaimedProcessing"]) == (messages[:3], [], 3, 0)
    # The fourth message, the stuck processing row, which stays as it was, and the burst's ack.
    assert (summary["deferred"], summary["failedPasses"]) == (3, [])
    assert await status_of(linked, waiting) == ("processing", None)

  async def test_runs_everything_when_no_deadline_is_given(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    for n in range(4):
      await stuck(linked, conversation, minutes=10 - n)
    summary = await worker.sweep()
    assert (summary["reclaimedReceived"], summary["deferred"]) == (4, 0)


class TestAPassThatCannotReadItsWork:
  async def test_names_the_pass_as_failed_and_still_runs_the_passes_after_it(self, linked: Linked, worker: Worker) -> None:
    conversation = await linked.conversation()
    await stuck(linked, conversation, minutes=6)
    crashed = await stuck(linked, conversation, minutes=6, processing_status="processing")
    worker.unreadable("read_stuck_received")
    summary = await worker.sweep()
    assert (summary["failedPasses"], summary["reclaimedReceived"], summary["reclaimedProcessing"]) == (["received"], 0, 1)
    assert worker.processed == [crashed]

  async def test_reports_every_scan_that_fails_each_under_its_own_name(self, worker: Worker) -> None:
    worker.unreadable("read_stuck_received", "read_stuck_processing", "read_stale_acks", "read_unacked_conversations", "read_asking_conversations")
    worker.unreadable("read_pinned_conversations", "count_failed_sends", "read_parked_with_context", "read_refused_notices")
    summary = await worker.sweep()
    assert summary["failedPasses"] == [
      "received",
      "processing",
      "pending_ack",
      "unacked",
      "question_ttl",
      "pin_expiry",
      "outbound_failures",
      "orphaned_parked",
      "error_notice_resend",
    ]
    assert worker.processed == []

  async def test_keeps_an_expired_company_question_as_it_is_when_its_staged_receipts_cannot_be_counted(self, linked: Linked, worker: Worker) -> None:
    context = {"company_options": linked.options(), "pending_question": question("company", 49)}
    await linked.conversation("awaiting_company", context)

    async def unknown(*_: Any, **__: Any) -> None:
      return None

    worker.patch.setattr(repository, "count_parked_messages", unknown)
    summary = await worker.sweep()
    assert (summary["failedPasses"], summary["expiredQuestions"]) == (["question_ttl"], 0)
    # The options are still there for a late answer.
    row = await linked.conversation_row()
    assert (row["state"], row["context"]) == ("awaiting_company", context)

  async def test_reports_a_clean_run_with_no_failed_pass(self, worker: Worker) -> None:
    summary = await worker.sweep()
    assert (summary["failedPasses"], summary["deferred"]) == ([], 0)


class TestListQuestionsPastTheir48Hours:
  async def in_flight(self, linked: Linked, hours: float) -> str:
    """An idle conversation holding a list question sent `hours` ago: the question's id."""
    question_id = str(uuid4())
    pending = question("list_question", hours, question_id=question_id, company_id=str(linked.companies[0]))
    await linked.conversation(context={"pending_question": pending})
    return question_id

  async def test_expires_one_on_an_idle_conversation_and_sends_nothing(self, linked: Linked, worker: Worker) -> None:
    question_id = await self.in_flight(linked, 49)
    summary = await worker.sweep()
    assert (summary["expiredQuestions"], summary["failedPasses"], linked.chat.sent) == (1, [], [])
    row = await linked.conversation_row()
    assert (row["state"], row["context"]) == ("idle", {"list_questions_expired": [question_id]})
    [event] = await linked.chat.rows("processing_history", "event_type = 'ChannelQuestionExpired'", "occurred_at")
    assert event["payload"] == {"channel": "whatsapp", "question_id": question_id, "question_type": "list_question"}
    assert event["company_id"] == linked.companies[0]

  async def test_leaves_one_inside_its_48_hours_in_flight(self, linked: Linked, worker: Worker) -> None:
    question_id = await self.in_flight(linked, 47)
    assert (await worker.sweep())["expiredQuestions"] == 0
    assert (await linked.conversation_row())["context"]["pending_question"]["question_id"] == question_id

  async def test_names_the_pass_when_its_scan_cannot_be_read(self, worker: Worker) -> None:
    worker.unreadable("read_expired_list_questions")
    summary = await worker.sweep()
    assert (summary["failedPasses"], summary["expiredQuestions"]) == (["list_question_ttl"], 0)
