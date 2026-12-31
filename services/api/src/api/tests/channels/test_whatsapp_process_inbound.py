"""Port of src/extensions/general/whatsapp-inbox/__tests__/{process-inbound,file-too-large}.test.ts, on Postgres: media rows through
process_inbound_message. The download, the upload pipeline and the company's quota are faked, as the TS mocked them; the last class runs
the real pipeline and the deferred run around it."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.documents.repository import Fetched
from api.rate_limit.inbox import InboxLimitResult
from api.supplier_invoices import inbox_common, upload_and_extract
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.whatsapp_harness import PHONE, WAMID, Linked, ago, context_of, current, inbox_item, question_events, received
from api.tests.import_export.backup_wire import Wire, answer
from api.whatsapp import company_question, graph_api, process_inbound, repository
from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, STAGED_AWAITING_COMPANY, STAGED_MEDIA_MAX_AGE
from api.whatsapp.graph_api import MAX_MEDIA_BYTES, DownloadedMedia, GraphApiError, MediaNotFound
from api.whatsapp.messages import Template
from api.whatsapp.phone_crypto import hash_phone
from api.whatsapp.process_inbound import ProcessOutcome, process_inbound_message, run_inbound_processing
from api.whatsapp.rows import iso_ms
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

# The harness and Intake put fakes in their place.
REAL_DOWNLOAD, REAL_LOOKUP = graph_api.download_media, graph_api.lookup_media
REAL_UPLOAD, REAL_QUOTA = upload_and_extract.upload_and_extract, inbox_common.check_inbox_quota


class Intake:
  """`linked`, one conversation and one received photo. `files` is what Meta serves for a media id, `uploads` what reached the pipeline."""

  def __init__(self, linked: Linked, patch: pytest.MonkeyPatch) -> None:
    self.linked, self.chat, self.session = linked, linked.chat, linked.chat.session
    self.file: bytes | Exception = b"\x01\x02\x03\x04"
    self.downloads: list[str] = []
    self.uploads: list[dict[str, Any]] = []
    self.upload: Callable[..., Awaitable[dict[str, Any]]] = self.files_it
    self.limit = InboxLimitResult(ok=True)
    patch.setattr(graph_api, "download_media", self._download)
    patch.setattr(upload_and_extract, "upload_and_extract", self._upload)
    patch.setattr(inbox_common, "check_inbox_quota", self._quota)

  async def _download(self, media_id: str) -> DownloadedMedia:
    self.downloads.append(media_id)
    if isinstance(self.file, Exception):
      raise self.file
    return DownloadedMedia(data=self.file, mime="image/jpeg", file_size=len(self.file))

  async def _upload(self, _session: Any, user_id: str, company_id: str, file: dict[str, Any], source: str, opts: dict[str, Any]) -> dict[str, Any]:
    self.uploads.append({"user_id": user_id, "company_id": company_id, "file": file, "source": source, "opts": opts})
    return await self.upload(company_id, opts)

  async def _quota(self, _session: Any, _company_id: str) -> InboxLimitResult:
    return self.limit

  async def files_it(self, company_id: str, opts: dict[str, Any]) -> dict[str, Any]:
    message = UUID(opts["channelMeta"]["whatsappMessageId"])
    item = await inbox_item(self.linked, company_id=UUID(company_id), whatsapp_message_id=message)
    return {"document_id": str(uuid4()), "inbox_item_id": str(item)}

  async def only_company(self) -> UUID:
    """The sender's other company is archived."""
    await self.session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :id"), {"id": self.linked.companies[1]})
    return self.linked.companies[0]

  async def photo(self, conversation: UUID, **over: Any) -> UUID:
    row = {
      "message_type": "image",
      "media_id": "media-new",
      "media_mime": "image/jpeg",
      "body_text": "lunch med kund",
      "sender_phone_hash": hash_phone(PHONE),
      **over,
    }
    return await received(self.linked, conversation, **row)

  async def process(self, message: UUID, via: Any = None) -> ProcessOutcome:
    return await process_inbound_message(self.session, message, company_selected_via=via)

  async def status(self) -> tuple[str, str | None]:
    row = await self.linked.message_row()
    return row["processing_status"], row["error_message"]

  async def the_item(self) -> dict[str, Any]:
    [item] = await self.chat.rows("invoice_inbox_items", "whatsapp_message_id IS NOT NULL")
    return item

  async def told_failure(self, message: UUID, **over: Any) -> None:
    """An M18 already sent about the message."""
    [row] = await self.chat.rows("whatsapp_messages", f"id = '{message}'")
    given = {"wamid": "wamid.M18", "delivery_status": "sent", **over}
    await self.chat.insert(
      "whatsapp_messages",
      direction="outbound",
      message_type="text",
      raw_payload={"template": str(Template.M18_ERROR)},
      correlation_id=row["correlation_id"],
      **given,
    )


@pytest_asyncio.fixture
async def intake(linked: Linked, monkeypatch: pytest.MonkeyPatch) -> Intake:
  return Intake(linked, monkeypatch)


class TestMediaIntake:
  async def test_files_the_receipt_and_sends_no_ack(self, intake: Intake) -> None:
    company = await intake.only_company()
    conversation = await intake.linked.conversation()
    message = await intake.photo(conversation, media_filename=None, raw_payload={"from": PHONE, "timestamp": "1754000000"})
    assert await intake.process(message) == ProcessOutcome("media_processed", conversation)

    assert (intake.chat.marked_read, intake.downloads) == ([WAMID], ["media-new"])
    [upload] = intake.uploads
    assert (upload["user_id"], upload["company_id"], upload["source"]) == (str(intake.linked.user), str(company), "whatsapp")
    assert (upload["file"]["type"], upload["file"]["name"].endswith(".jpg")) == ("image/jpeg", True)
    assert upload["opts"] == {"channelMeta": {"whatsappMessageId": str(message), "caption": "lunch med kund"}, "actorId": "whatsapp-inbound"}
    item = await intake.the_item()
    assert item["channel_context"]["company_selected_via"] == "single"
    row = await intake.linked.message_row()
    assert (row["processing_status"], row["inbox_item_id"], row["attempts"]) == ("done", item["id"], 1)
    # The ack is the burst winner's.
    assert intake.chat.sent == []
    [arrival] = await intake.chat.rows("arrivals")
    assert (arrival["source"], arrival["source_ref"], arrival["message_text"]) == ("whatsapp", WAMID, None)
    assert arrival["received_at"] == datetime.fromtimestamp(1754000000, UTC)
    assert {row["output_id"] for row in await intake.chat.rows("arrival_outputs")} >= {item["id"]}

  async def test_a_single_company_re_opens_the_receipts_parked_behind_a_company_question(self, intake: Intake) -> None:
    await intake.only_company()
    parked = await intake.linked.asked("idle", parked=2)
    await intake.process(await intake.photo((await intake.linked.conversation_row())["id"]))
    reopened = await intake.chat.rows("whatsapp_messages", "wamid LIKE 'wamid.STG%'")
    assert [(row["processing_status"], row["error_message"]) for row in reopened] == [("received", None)] * 2
    assert intake.chat.kicks == [(parked, None)]

  async def test_a_drained_receipt_meta_refuses_stays_expired_and_the_sender_is_told_once(self, intake: Intake) -> None:
    await intake.only_company()
    [too_old, served, refused] = await intake.linked.asked("idle", parked=3)
    await intake.session.execute(
      text("UPDATE whatsapp_messages SET created_at = :at WHERE id = :id"), {"at": datetime.now(UTC) - STAGED_MEDIA_MAX_AGE * 2, "id": too_old}
    )
    intake.chat.media["media-3"] = MediaNotFound(400, "Media lookup failed (400)")
    await intake.process(await intake.photo((await intake.linked.conversation_row())["id"]))
    markers = {row["id"]: row["error_message"] for row in await intake.chat.inbound()}
    assert (markers[too_old], markers[served], markers[refused]) == (COMPANY_CHOICE_EXPIRED, None, COMPANY_CHOICE_EXPIRED)
    [notice] = intake.chat.sent
    assert notice.template == Template.M20_RECEIPTS_EXPIRED
    assert "2" in notice.body
    assert intake.chat.kicks == [([served], None)]

  async def test_a_pin_or_a_default_drains_nothing(self, intake: Intake) -> None:
    await intake.linked.asked("awaiting_company", parked=1)
    await intake.session.execute(text("UPDATE whatsapp_phone_links SET default_company_id = :c"), {"c": intake.linked.companies[0]})
    await intake.process(await intake.photo((await intake.linked.conversation_row())["id"]))
    [parked] = await intake.chat.rows("whatsapp_messages", "wamid = 'wamid.STG1'")
    assert parked["error_message"] == STAGED_AWAITING_COMPANY
    assert intake.chat.kicks == []
    assert (await current(intake.linked)).state == "awaiting_company"

  async def test_a_single_company_clears_the_dead_question_and_nothing_else(self, intake: Intake) -> None:
    await intake.only_company()
    budget = {"day_key": "2026-08-01", "count": 1}
    pending = {"type": "company", "inbox_item_id": None, "asked_at": "2026-08-01T09:30:00Z"}
    context = {"company_options": intake.linked.options(), "pending_question": pending, "budget": budget}
    await intake.process(await intake.photo(await intake.linked.conversation("awaiting_company", context)))
    after = await current(intake.linked)
    assert (after.state, after.context) == ("idle", {"budget": budget})

  async def test_options_kept_past_the_48_hours_are_cleared_too(self, intake: Intake) -> None:
    await intake.only_company()
    await intake.process(await intake.photo(await intake.linked.conversation("idle", {"company_options": intake.linked.options()})))
    after = await current(intake.linked)
    assert (after.state, after.context) == ("idle", {})

  async def test_a_representation_question_is_left_alone(self, intake: Intake) -> None:
    await intake.only_company()
    pending = {"type": "representation", "inbox_item_id": str(uuid4()), "asked_at": "2026-08-01T09:30:00Z"}
    conversation = await intake.linked.conversation("awaiting_representation", {"pending_question": pending})
    before = await current(intake.linked)
    await intake.process(await intake.photo(conversation))
    assert await current(intake.linked) == before

  async def test_a_lost_claim_does_nothing(self, intake: Intake) -> None:
    message = await intake.photo(await intake.linked.conversation(), processing_status="processing")
    assert await intake.process(message) == ProcessOutcome("none")
    assert (intake.downloads, intake.uploads, intake.chat.sent) == ([], [], [])
    assert (await intake.linked.message_row())["attempts"] == 0

  async def test_a_type_the_inbox_cannot_take_is_refused_without_a_download(self, intake: Intake) -> None:
    await intake.process(await intake.photo(await intake.linked.conversation(), media_mime="video/mp4", message_type="document"))
    assert (intake.downloads, intake.uploads) == ([], [])
    assert intake.chat.templates() == [Template.M15_UNSUPPORTED]
    assert await intake.status() == ("skipped", "Unsupported media type: video/mp4")

  async def test_several_companies_and_no_pin_or_default_parks_the_row_and_asks(self, intake: Intake) -> None:
    conversation = await intake.linked.conversation()
    assert await intake.process(await intake.photo(conversation)) == ProcessOutcome("media_staged", conversation)
    assert (intake.downloads, intake.uploads) == ([], [])
    assert await intake.status() == ("skipped", STAGED_AWAITING_COMPANY)
    [ask] = intake.chat.sent
    assert (ask.template, ask.to) == (Template.M6_COMPANY_QUESTION, PHONE)

  async def test_a_failed_membership_query_releases_the_row_for_the_sweep(self, intake: Intake, monkeypatch: pytest.MonkeyPatch) -> None:
    read = repository.read_receipt_companies

    async def fails(*_: Any) -> Fetched:
      # Only this read: the company question reads them again, and must not be reached.
      monkeypatch.setattr(repository, "read_receipt_companies", read)
      return Fetched(rows=[], error={"message": "connection reset"})

    monkeypatch.setattr(repository, "read_receipt_companies", fails)
    assert await intake.process(await intake.photo(await intake.linked.conversation())) == ProcessOutcome("none")
    assert (intake.downloads, intake.uploads, intake.chat.sent) == ([], [], [])
    assert await intake.status() == ("received", None)

  async def test_the_row_is_un_parked_when_the_options_could_not_be_read(self, intake: Intake, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> str:
      return "transient_error"

    monkeypatch.setattr(company_question, "ask_company_question", fails)
    assert await intake.process(await intake.photo(await intake.linked.conversation())) == ProcessOutcome("none")
    assert await intake.status() == ("received", None)

  @pytest.mark.parametrize("chosen_via", [None, "button"])
  async def test_a_live_pin_wins_over_the_default_and_slides(self, intake: Intake, chosen_via: str | None) -> None:
    pinned, other = intake.linked.companies
    await intake.session.execute(text("UPDATE whatsapp_phone_links SET default_company_id = :c"), {"c": other})
    expires = datetime.now(UTC) + timedelta(hours=2)
    conversation = await intake.linked.conversation("idle", {"pin_expires_at": iso_ms(expires)}, pinned)
    await intake.process(await intake.photo(conversation), chosen_via)
    assert intake.uploads[0]["company_id"] == str(pinned)
    slid = datetime.fromisoformat((await current(intake.linked)).context["pin_expires_at"])
    assert slid > expires + timedelta(hours=5)
    # A receipt that waited for the company answer says how it was given.
    assert (await intake.the_item())["channel_context"]["company_selected_via"] == (chosen_via or "pin")

  async def test_an_expired_pin_no_longer_counts(self, intake: Intake) -> None:
    conversation = await intake.linked.conversation("idle", {"pin_expires_at": iso_ms(ago(seconds=1))}, intake.linked.companies[0])
    assert (await intake.process(await intake.photo(conversation))).kind == "media_staged"
    assert intake.uploads == []
    assert intake.chat.templates() == [Template.M6_COMPANY_QUESTION]

  async def test_the_default_company_is_used_while_the_sender_is_a_member(self, intake: Intake) -> None:
    default = intake.linked.companies[1]
    await intake.session.execute(text("UPDATE whatsapp_phone_links SET default_company_id = :c"), {"c": default})
    await intake.process(await intake.photo(await intake.linked.conversation()))
    assert intake.uploads[0]["company_id"] == str(default)
    assert (await intake.the_item())["channel_context"]["company_selected_via"] == "default"

  @pytest.mark.parametrize(("scope", "template"), [("minute", Template.M17_RATE_LIMITED), ("day", Template.M17_RATE_LIMITED_DAY)])
  async def test_over_the_quota_the_file_is_dropped_recorded_and_answered(self, intake: Intake, scope: Any, template: Template) -> None:
    company = await intake.only_company()
    intake.limit = InboxLimitResult(ok=False, scope=scope, retry_after_sec=60)
    await intake.process(await intake.photo(await intake.linked.conversation()))
    [event] = await intake.chat.rows("processing_history", "event_type = 'RateLimitedDropped'", "occurred_at")
    assert (event["company_id"], event["payload"]["scope"]) == (company, scope)
    assert intake.chat.templates() == [template]
    assert (intake.downloads, intake.uploads) == ([], [])
    assert await intake.status() == ("skipped", "Rate limited")

  async def test_over_the_quota_is_said_once_per_window(self, intake: Intake) -> None:
    await intake.only_company()
    intake.limit = InboxLimitResult(ok=False, scope="minute", retry_after_sec=60)
    await intake.chat.replied(Template.M17_RATE_LIMITED_DAY, ago(minutes=5))
    await intake.process(await intake.photo(await intake.linked.conversation()))
    assert intake.chat.sent == []

  async def test_a_file_the_company_already_has_is_a_duplicate(self, intake: Intake) -> None:
    company = await intake.only_company()
    document = await intake.chat.insert(
      "document_attachments",
      user_id=intake.linked.user,
      company_id=company,
      storage_path=f"documents/{company}/{intake.linked.user}/{uuid4()}.jpg",
      file_name="kvitto.jpg",
      mime_type="image/jpeg",
      sha256_hash="9f64a747e1b97f131fabb6b447296c9b6f0201e79fb3c5356e6c77e89b6a806a",
    )
    await intake.process(await intake.photo(await intake.linked.conversation()))
    assert intake.uploads == []
    assert intake.chat.templates() == [Template.M4_DUPLICATE]
    assert (await intake.status())[0] == "skipped"
    # The message arrived all the same.
    assert [row["output_id"] for row in await intake.chat.rows("arrival_outputs")] == [document]

  async def test_a_new_file_answers_the_re_send_question_and_supersedes_the_old_item(self, intake: Intake) -> None:
    await intake.only_company()
    asked = {"type": "resend", "asked_at": "2026-08-01T09:30:00Z"}
    old = await inbox_item(
      intake.linked,
      channel_context={"channel": "whatsapp", "quality": {"resend_requested_at": asked["asked_at"]}, "pending_question": {**asked, "status": "open"}},
    )
    question = {**asked, "inbox_item_id": str(old)}
    context = {"pending_question": question, "recent_questions": [{**question, "status": "open"}]}
    await intake.process(await intake.photo(await intake.linked.conversation("awaiting_resend", context)))
    superseded = await context_of(intake.linked, old)
    assert superseded["quality"] == {"resend_requested_at": asked["asked_at"], "resent": True, "superseded": True}
    assert superseded["pending_question"]["status"] == "answered"
    after = await current(intake.linked)
    assert (after.state, "pending_question" in after.context) == ("idle", False)
    assert after.context["recent_questions"][0]["status"] == "answered"
    assert await question_events(intake.linked) == [("ChannelQuestionAnswered", str(old))]

  async def test_a_failure_ends_as_error_with_one_m18(self, intake: Intake) -> None:
    await intake.only_company()
    intake.file = GraphApiError("Media download failed (500)", 500)
    await intake.process(await intake.photo(await intake.linked.conversation()))
    assert await intake.status() == ("error", "Media download failed (500)")
    assert intake.chat.templates() == [Template.M18_ERROR]

  async def test_a_re_claim_still_says_so_when_the_first_attempt_died_silently(self, intake: Intake) -> None:
    await intake.only_company()
    intake.file = GraphApiError("still failing")
    message = await intake.photo(await intake.linked.conversation(), attempts=1)
    # A notice Meta refused never reached the sender.
    await intake.told_failure(message, wamid=None, delivery_status="failed")
    await intake.process(message)
    assert (await intake.status())[0] == "error"
    assert intake.chat.templates() == [Template.M18_ERROR]

  async def test_m18_is_never_repeated_for_the_same_message(self, intake: Intake) -> None:
    await intake.only_company()
    intake.file = GraphApiError("still failing")
    message = await intake.photo(await intake.linked.conversation(), attempts=2)
    await intake.told_failure(message)
    await intake.process(message)
    assert (await intake.status())[0] == "error"
    assert intake.chat.sent == []

  async def test_adopts_the_item_another_worker_already_created(self, intake: Intake) -> None:
    await intake.only_company()
    message = await intake.photo(await intake.linked.conversation())
    winner = await inbox_item(intake.linked, whatsapp_message_id=message)
    await intake.process(message)
    assert (intake.downloads, intake.uploads) == ([], [])
    row = await intake.linked.message_row()
    assert (row["processing_status"], row["inbox_item_id"]) == ("done", winner)


class TestLinkedSenderSilencesBecomeReplies:
  async def test_a_row_without_its_media_reference_owns_the_failure(self, intake: Intake) -> None:
    await intake.process(await intake.photo(await intake.linked.conversation(), media_id=None))
    assert (await intake.status())[0] == "error"
    [notice] = intake.chat.sent
    assert (notice.template, notice.to) == (Template.M18_ERROR, PHONE)

  @pytest.mark.parametrize("greeted", [False, True])
  async def test_a_link_revoked_meanwhile_is_answered_with_the_unlinked_greeting_within_its_throttle(self, intake: Intake, greeted: bool) -> None:
    message = await intake.photo(await intake.linked.conversation())
    await intake.session.execute(text("UPDATE whatsapp_phone_links SET revoked_at = now()"))
    if greeted:
      await intake.chat.replied(Template.M1_UNLINKED, ago(minutes=30))
    await intake.process(message)
    assert (await intake.status())[0] == "skipped"
    assert [(sent.template, sent.to) for sent in intake.chat.sent] == ([] if greeted else [(Template.M1_UNLINKED, PHONE)])


class TestAFileOverTheSizeLimit:
  """The real download runs, against a faked Graph API: the size guard that refuses the file is the one in production."""

  @pytest.fixture
  def log(self, monkeypatch: pytest.MonkeyPatch) -> RecordingLog:
    recorder = RecordingLog()
    monkeypatch.setattr(process_inbound, "log", recorder)
    return recorder

  async def process(self, linked: Linked, wire: Wire, monkeypatch: pytest.MonkeyPatch, lookup: httpx.Response) -> None:
    intake = Intake(linked, monkeypatch)
    monkeypatch.setattr(graph_api, "download_media", REAL_DOWNLOAD)
    monkeypatch.setattr(graph_api, "lookup_media", REAL_LOOKUP)
    await intake.only_company()
    wire.answers(lookup)
    await intake.process(await intake.photo(await linked.conversation(), media_mime="application/pdf", media_filename="avtal.pdf", message_type="document"))
    assert (await intake.status())[0] == "error"

  async def test_the_sender_is_told_the_limit_and_it_is_a_warning(self, linked: Linked, wire: Wire, monkeypatch: pytest.MonkeyPatch, log: RecordingLog) -> None:
    lookup = answer({"url": "https://lookaside.example/m1", "mime_type": "application/pdf", "file_size": 25 * 1024 * 1024})
    await self.process(linked, wire, monkeypatch, lookup)
    [reply] = linked.chat.sent
    assert reply.template == Template.M29_FILE_TOO_LARGE
    assert "för stor" in reply.body
    assert f" {MAX_MEDIA_BYTES // (1024 * 1024)} MB" in reply.body
    assert "försök igen" not in reply.body.lower()
    assert [message for message, _ in log.calls["warn"]] == ["WhatsApp file over the size limit"]
    assert log.calls["error"] == []

  async def test_any_other_failure_keeps_m18_and_its_error(self, linked: Linked, wire: Wire, monkeypatch: pytest.MonkeyPatch, log: RecordingLog) -> None:
    await self.process(linked, wire, monkeypatch, answer("upstream", 500))
    assert linked.chat.templates() == [Template.M18_ERROR]
    [(message, error)] = log.calls["error"]
    assert (message, str(error)) == ("WhatsApp intake processing failed", "Media lookup failed (500)")
    assert log.calls["warn"] == []


class TestBeyondTheTsCases:
  async def test_an_upload_another_worker_won_adopts_its_item(self, intake: Intake) -> None:
    await intake.only_company()
    message = await intake.photo(await intake.linked.conversation())

    async def loses(company_id: str, opts: dict[str, Any]) -> dict[str, Any]:
      await intake.files_it(company_id, opts)
      raise RuntimeError("Failed to create inbox item: duplicate key")

    intake.upload = loses
    await intake.process(message)
    row = await intake.linked.message_row()
    assert (row["processing_status"], row["inbox_item_id"]) == ("done", (await intake.the_item())["id"])
    assert intake.chat.sent == []

  async def test_the_deferred_run_files_a_receipt_through_the_real_pipeline_and_acks_it_after_the_debounce(
    self, linked: Linked, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    intake = Intake(linked, monkeypatch)
    monkeypatch.setattr(upload_and_extract, "upload_and_extract", REAL_UPLOAD)
    monkeypatch.setattr(inbox_common, "check_inbox_quota", REAL_QUOTA)
    intake.file = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + uuid4().bytes
    company = await intake.only_company()
    conversation = await linked.conversation()
    due = datetime.now(UTC) + timedelta(seconds=12)
    await intake.session.execute(
      text("UPDATE whatsapp_conversations SET service_window_expires_at = :open, debounce_until = :due, pending_ack = true"),
      {"open": ago(hours=-1), "due": due},
    )
    waits: list[timedelta] = []

    async def sleep(wait: timedelta) -> None:
      waits.append(wait)
      await intake.session.execute(text("UPDATE whatsapp_conversations SET debounce_until = :due"), {"due": ago(seconds=1)})

    monkeypatch.setattr(process_inbound, "_sleep", sleep)
    message = await intake.photo(conversation, media_filename="kvitto.jpg")
    await run_inbound_processing(intake.session, [message, uuid4()])

    item = await intake.the_item()
    assert (item["company_id"], item["source"], item["whatsapp_message_id"]) == (company, "whatsapp", message)
    assert (item["channel_context"]["caption"], item["channel_context"]["company_selected_via"]) == ("lunch med kund", "single")
    [document] = await intake.chat.rows("document_attachments")
    assert (document["id"], document["upload_source"]) == (item["document_id"], "whatsapp")
    [wait] = waits
    assert timedelta(seconds=5) < wait <= timedelta(seconds=12)
    # Nothing read it (no AI on the plan), but the caption says it was a business lunch.
    [ack] = intake.chat.sent
    assert (ack.template, ack.reply.inbox_item_id) == (Template.M7_REPRESENTATION, item["id"])
    assert "lästes inte av" in ack.body
    assert (await linked.message_row())["acked_at"] is not None

  async def test_the_kick_hands_the_rows_to_the_worker_and_never_raises(self, whatsapp_settings: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from api import worker

    jobs: list[tuple[Any, ...]] = []
    monkeypatch.setattr(worker, "enqueue_job", lambda *args, **kwargs: jobs.append((*args, json.dumps(kwargs))))
    message = uuid4()
    process_inbound.kick_inbound_processing([])
    process_inbound.kick_inbound_processing([message], company_selected_via="button")
    assert jobs == [("whatsapp.process_inbound", [str(message)], '{"company_selected_via": "button"}')]

    def unavailable(*_: Any, **__: Any) -> None:
      raise RuntimeError("no job queue here")

    monkeypatch.setattr(worker, "enqueue_job", unavailable)
    process_inbound.kick_inbound_processing([message])
