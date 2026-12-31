"""Port of src/extensions/general/whatsapp-inbox/__tests__/company-question.test.ts, on Postgres: what the TS asserted of the statements
it sent is asserted here of the rows."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.zod import js_length
from api.documents.repository import Fetched
from api.tests.channels.whatsapp_harness import PHONE, Linked, ago
from api.tests.fixtures.pg import insert_company, insert_company_member
from api.whatsapp import repository
from api.whatsapp.company_question import (
  AppliedCompanyChoice,
  AskCompanyQuestionOutcome,
  DrainedParkedRows,
  RejectedCompanyChoice,
  apply_company_choice,
  ask_company_question,
  drain_parked_rows,
  load_company_options,
)
from api.whatsapp.conversation import COMPANY_CHOICE_EXPIRED, NO_COMPANY_OPTIONS, STAGED_AWAITING_COMPANY, STAGED_MEDIA_MAX_AGE
from api.whatsapp.graph_api import ChoiceOption, MediaNotFound, ReplyBase, SendResult, truncate_title, unique_titles
from api.whatsapp.messages import Template
from api.whatsapp.rows import Conversation, PhoneLink
from sqlalchemy import text

database = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_settings")]

RESET = Fetched(rows=[], error={"code": "08006", "message": "connection reset"})
REJECTED = SendResult(ok=False, error_detail="Send failed (HTTP 400): Duplicate button title", failure="http_rejected")
TIMED_OUT = SendResult(ok=False, error_detail="Send errored: WhatsApp send timed out after 10000ms", failure="transport_error")


async def execute(linked: Linked, sql: str, **params: Any) -> None:
  await linked.chat.session.execute(text(sql), params)


async def member_of(linked: Linked, n: int) -> None:
  """The sender belongs to Bolag A AB, Bolag B AB and so on: n companies."""
  for i in range(2, n):
    company = await insert_company(linked.chat.session, linked.user, name=f"Bolag {chr(65 + i)} AB")
    await insert_company_member(linked.chat.session, company, linked.user, "admin")
    linked.companies.append(company)


async def current(linked: Linked) -> Conversation:
  return Conversation.of(await linked.conversation_row())


async def ask(linked: Linked, *, staged: int = 1, conversation: Conversation | None = None) -> AskCompanyQuestionOutcome:
  read = conversation or await current(linked)
  link = PhoneLink.of(await linked.link_row())
  return await ask_company_question(linked.chat.session, conversation=read, link=link, to=PHONE, reply=ReplyBase(conversation_id=read.id), staged_count=staged)


async def choose(linked: Linked, choice: str | int) -> AppliedCompanyChoice | RejectedCompanyChoice:
  read = await current(linked)
  return await apply_company_choice(
    linked.chat.session,
    conversation=read,
    link=PhoneLink.of(await linked.link_row()),
    choice=choice,
    via="numbered" if isinstance(choice, int) else "button",
    to=PHONE,
    reply=ReplyBase(conversation_id=read.id),
  )


async def markers(linked: Linked) -> list[tuple[str, str | None]]:
  return [(row["processing_status"], row["error_message"]) for row in await linked.chat.inbound()]


PARKED = ("skipped", STAGED_AWAITING_COMPANY)
EXPIRED = ("skipped", COMPANY_CHOICE_EXPIRED)
RELEASED = ("received", None)


class TestAskCompanyQuestion:
  pytestmark = database

  async def test_uses_reply_buttons_for_up_to_3_companies_ids_are_company_ids(self, linked: Linked) -> None:
    await member_of(linked, 3)
    archived = await insert_company(linked.chat.session, linked.user, name="Bolag A AB")
    await insert_company_member(linked.chat.session, archived, linked.user, "owner")
    await execute(linked, "UPDATE companies SET archived_at = now() WHERE id = :id", id=archived)
    await linked.conversation()

    assert await ask(linked) == "asked"

    [sent] = linked.chat.sent
    assert (sent.kind, sent.template) == ("buttons", Template.M6_COMPANY_QUESTION)
    # Archived companies are never offered.
    assert sent.buttons == [ChoiceOption(str(id_), name) for id_, name in zip(linked.companies, ("Bolag A AB", "Bolag B AB", "Bolag C AB"), strict=True)]
    assert "Vilket företag" in sent.body
    asked = await current(linked)
    # The options are stored for digit replies too.
    assert asked.state == "awaiting_company"
    assert [option["id"] for option in asked.context["company_options"]] == [str(company) for company in linked.companies]
    assert asked.context["pending_question"]["type"] == "company"

  async def test_an_invoicing_only_membership_takes_no_receipts(self, linked: Linked) -> None:
    await execute(linked, "UPDATE company_members SET role = 'invoicer' WHERE company_id = :c", c=linked.companies[1])
    options = await load_company_options(linked.chat.session, linked.user)
    assert options is not None
    assert [option.name for option in options] == ["Bolag A AB"]

  async def test_the_digits_follow_the_swedish_alphabet_and_stop_at_30(self, linked: Linked) -> None:
    for name in ("Östen AB", "Ärlig AB", "Åsen AB", "zeta AB"):
      company = await insert_company(linked.chat.session, linked.user, name=name)
      await insert_company_member(linked.chat.session, company, linked.user, "owner")
    options = await load_company_options(linked.chat.session, linked.user)
    assert options is not None
    assert [option.name for option in options] == ["Bolag A AB", "Bolag B AB", "zeta AB", "Åsen AB", "Ärlig AB", "Östen AB"]
    await member_of(linked, 32)
    assert len(await load_company_options(linked.chat.session, linked.user) or []) == 30

  @pytest.mark.parametrize(("companies", "kind", "staged"), [(3, "buttons", 1), (5, "list", 2)])
  async def test_a_rejected_interactive_send_falls_back_to_the_numbered_text(self, linked: Linked, companies: int, kind: str, staged: int) -> None:
    await member_of(linked, companies)
    await linked.conversation()
    linked.chat.refuses[kind] = REJECTED

    assert await ask(linked, staged=staged) == "asked"

    assert [(sent.kind, sent.template, sent.to) for sent in linked.chat.sent] == [
      (kind, Template.M6_COMPANY_QUESTION, PHONE),
      ("text", Template.M6_COMPANY_QUESTION, PHONE),
    ]
    body = linked.chat.sent[1].body
    assert "1. Bolag A AB" in body
    assert f"{companies}. Bolag {chr(64 + companies)} AB" in body
    assert "Svara med en siffra" in body
    assert ("kvittona" in body) == (staged > 1)
    # The question stays armed.
    asked = await current(linked)
    assert asked.state == "awaiting_company"
    assert len(asked.context["company_options"]) == companies

  async def test_rolls_back_only_when_the_numbered_fallback_also_fails(self, linked: Linked) -> None:
    await linked.conversation(context={"pin_source": "list"})
    linked.chat.refuses.update(buttons=REJECTED, text=REJECTED)
    assert await ask(linked) == "not_asked"
    assert [sent.kind for sent in linked.chat.sent] == ["buttons", "text"]
    rolled_back = await current(linked)
    assert (rolled_back.state, rolled_back.context) == ("idle", {"pin_source": "list"})

  async def test_does_not_resend_on_a_transport_error_meta_may_have_delivered_the_question(self, linked: Linked) -> None:
    await linked.conversation()
    linked.chat.refuses["buttons"] = TIMED_OUT
    states: list[str] = []

    async def record() -> None:
      # Nothing written so far is still uncommitted: a tap handled on another connection finds the question, and no row lock is held.
      assert not linked.chat.session.in_transaction()
      states.append((await current(linked)).state)

    linked.chat.on_send = record
    assert await ask(linked) == "not_asked"
    assert [sent.kind for sent in linked.chat.sent] == ["buttons"]
    # The state is committed before the send, and undone after it.
    assert [*states, (await current(linked)).state] == ["awaiting_company", "idle"]

  async def test_a_newer_question_is_not_rolled_back(self, linked: Linked) -> None:
    await linked.conversation()
    linked.chat.refuses["buttons"] = TIMED_OUT

    async def asked_again() -> None:
      context = (await current(linked)).context
      await linked.written_elsewhere({**context, "pending_question": {**context["pending_question"], "asked_at": "2099-01-01T00:00:00.000Z"}})

    linked.chat.on_send = asked_again
    assert await ask(linked) == "not_asked"
    left = await current(linked)
    assert (left.state, left.context["pending_question"]["asked_at"]) == ("awaiting_company", "2099-01-01T00:00:00.000Z")

  async def test_uses_a_list_message_for_4_to_10_companies(self, linked: Linked) -> None:
    await member_of(linked, 5)
    await linked.conversation()
    await ask(linked, staged=2)
    [sent] = linked.chat.sent
    assert (sent.kind, len(sent.rows), sent.button_label) == ("list", 5, "Välj företag")
    assert "kvittona" in sent.body

  async def test_a_numbered_text_list_for_more_than_10_companies(self, linked: Linked) -> None:
    await member_of(linked, 11)
    await linked.conversation()
    await ask(linked)
    [sent] = linked.chat.sent
    assert sent.kind == "text"
    for part in ("1. ", "11. ", "Svara med en siffra"):
      assert part in sent.body

  async def test_asks_exactly_once_a_lost_guarded_transition_sends_nothing(self, linked: Linked) -> None:
    await linked.conversation()
    read = await current(linked)
    # Another worker already moved it to awaiting_company.
    await execute(linked, "UPDATE whatsapp_conversations SET state = 'awaiting_company'")
    assert await ask(linked, conversation=read) == "not_asked"
    assert linked.chat.sent == []

  async def test_a_failed_company_query_is_transient_nothing_sent_nothing_marked(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.asked("idle", parked=1)
    before = await current(linked)

    async def failing(*_: Any) -> Fetched:
      return RESET

    monkeypatch.setattr(repository, "read_receipt_companies", failing)
    assert await ask(linked) == "transient_error"
    assert (linked.chat.sent, await current(linked), await markers(linked)) == ([], before, [PARKED])

  async def test_genuinely_zero_options_re_marks_the_staged_rows_and_sends_one_actionable_m19(self, linked: Linked) -> None:
    [staged, processed] = await linked.asked("idle", parked=2)
    await execute(linked, "DELETE FROM company_members")
    await execute(linked, "UPDATE whatsapp_messages SET error_message = 'Unsupported media type' WHERE id = :id", id=processed)
    before = await current(linked)

    assert await ask(linked) == "no_options"

    # Exactly the rows parked behind this episode.
    marked = {row["id"]: row["error_message"] for row in await linked.chat.inbound()}
    assert marked == {staged: NO_COMPANY_OPTIONS, processed: "Unsupported media type"}
    assert linked.chat.templates() == [Template.M19_NO_COMPANY]
    # No question is ever parked: there is nothing to answer.
    assert await current(linked) == before

  @pytest.mark.parametrize(("minutes", "notices"), [(9, 0), (11, 1)])
  async def test_suppresses_a_repeat_m19_inside_the_burst_window(self, linked: Linked, minutes: int, notices: int) -> None:
    conversation = await linked.conversation()
    await execute(linked, "DELETE FROM company_members")
    await linked.chat.insert(
      "whatsapp_messages",
      direction="outbound",
      message_type="text",
      conversation_id=conversation,
      raw_payload={"template": str(Template.M19_NO_COMPANY)},
      created_at=ago(minutes=minutes),
    )
    assert await ask(linked, staged=2) == "no_options"
    assert len(linked.chat.sent) == notices


class TestApplyCompanyChoice:
  pytestmark = database

  async def test_a_digit_pins_the_company_for_8h_confirms_and_re_opens_the_parked_rows(self, linked: Linked) -> None:
    parked = await linked.asked(parked=2)
    before = datetime.now(UTC)

    applied = await choose(linked, 2)

    assert applied == AppliedCompanyChoice(company_id=linked.companies[1], company_name="Bolag B AB", staged_message_ids=parked)
    pinned = await current(linked)
    assert (pinned.state, pinned.company_id, pinned.pending_ack) == ("idle", linked.companies[1], True)
    assert pinned.context["pin_source"] == "numbered"
    assert "company_options" not in pinned.context
    pin = datetime.fromisoformat(pinned.context["pin_expires_at"]) - before
    assert timedelta(hours=7.9) < pin < timedelta(hours=8.1)
    [confirm] = linked.chat.sent
    assert confirm.template == Template.M6_COMPANY_CONFIRM
    assert "Bolag B AB" in confirm.body
    assert "byt" in confirm.body
    assert await markers(linked) == [RELEASED, RELEASED]

  async def test_a_company_archived_since_the_question_was_asked_is_rejected(self, linked: Linked) -> None:
    await linked.asked()
    await execute(linked, "UPDATE companies SET archived_at = now() WHERE id = :id", id=linked.companies[1])
    assert await choose(linked, 2) == "not_member"

  async def test_an_interactive_answer_maps_the_payload_id_directly(self, linked: Linked) -> None:
    await linked.asked()
    applied = await choose(linked, str(linked.companies[0]))
    assert applied == AppliedCompanyChoice(company_id=linked.companies[0], company_name="Bolag A AB", staged_message_ids=[])

  async def test_rejects_a_company_the_sender_is_not_a_member_of(self, linked: Linked) -> None:
    await linked.asked()
    before = await current(linked)
    assert await choose(linked, str(uuid4())) == "not_member"
    assert (linked.chat.sent, await current(linked)) == ([], before)

  async def test_rejects_an_out_of_range_digit(self, linked: Linked) -> None:
    # Ordinary user input (a typo): the caller repeats the options.
    await linked.asked()
    assert await choose(linked, 9) == "invalid_option"
    assert linked.chat.sent == []

  async def test_a_failed_membership_query_is_unresolved_not_not_a_member(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.asked()
    before = await current(linked)

    async def failing(*_: Any) -> Fetched:
      return RESET

    monkeypatch.setattr(repository, "find_receipt_membership", failing)
    assert await choose(linked, str(linked.companies[0])) == "lookup_failed"
    assert await current(linked) == before

  async def test_a_second_tap_after_the_choice_was_applied_confirms_nothing(self, linked: Linked) -> None:
    await linked.conversation()
    before = await current(linked)
    assert await choose(linked, str(linked.companies[0])) == "already_applied"
    assert (linked.chat.sent, await current(linked)) == ([], before)


class TestDrainParkedRows:
  pytestmark = database

  async def drain(self, linked: Linked) -> DrainedParkedRows:
    return await drain_parked_rows(linked.chat.session, (await current(linked)).id)

  def fail(self, monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    async def failing(*_: Any, **__: Any) -> Fetched:
      return RESET

    monkeypatch.setattr(repository, query, failing)

  async def age(self, linked: Linked, message_id: UUID, by: timedelta) -> None:
    await execute(linked, "UPDATE whatsapp_messages SET created_at = :at WHERE id = :id", id=message_id, at=datetime.now(UTC) - by)

  async def test_releases_only_the_rows_meta_still_serves_and_stamps_the_ones_it_refuses(self, linked: Linked) -> None:
    parked = await linked.asked(parked=3)
    linked.chat.media["media-2"] = MediaNotFound(400, "Media lookup failed (400)")
    linked.chat.media["media-3"] = MediaNotFound(503, "Media lookup failed (503)")
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=[parked[0]], expired_count=1, failed=False)
    assert linked.chat.looked_up == ["media-1", "media-2", "media-3"]
    # The 503 row stays parked for the next pass.
    assert await markers(linked) == [RELEASED, EXPIRED, PARKED]

  async def test_stamps_rows_past_the_outer_bound_without_asking_meta(self, linked: Linked) -> None:
    [older, old, young] = await linked.asked(parked=3)
    await self.age(linked, older, STAGED_MEDIA_MAX_AGE + timedelta(days=1))
    await self.age(linked, old, STAGED_MEDIA_MAX_AGE + timedelta(seconds=5))
    await self.age(linked, young, STAGED_MEDIA_MAX_AGE - timedelta(seconds=30))
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=[young], expired_count=2, failed=False)
    assert linked.chat.looked_up == ["media-3"]
    assert await markers(linked) == [EXPIRED, EXPIRED, RELEASED]

  async def test_leaves_a_row_parked_when_the_probe_itself_errors(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    # Our outage is not its expiry.
    await linked.asked(parked=1)

    async def timed_out(_media_id: str) -> None:
      raise TimeoutError("WhatsApp media lookup timed out")

    monkeypatch.setattr("api.whatsapp.graph_api.lookup_media", timed_out)
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=[], expired_count=0, failed=False)
    assert await markers(linked) == [PARKED]

  async def test_releases_a_parked_row_that_has_no_media_id_at_all(self, linked: Linked) -> None:
    parked = await linked.asked(parked=1)
    await execute(linked, "UPDATE whatsapp_messages SET media_id = NULL")
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=parked, expired_count=0, failed=False)
    assert linked.chat.looked_up == []

  async def test_probes_at_most_ten_rows_oldest_first(self, linked: Linked) -> None:
    parked = await linked.asked(parked=12)
    assert (await self.drain(linked)).reopened_ids == parked[:10]

  async def test_a_failed_expiry_stamp_still_re_opens_the_recoverable_rows(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    parked = await linked.asked(parked=1)
    self.fail(monkeypatch, "mark_parked_messages")
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=parked, expired_count=0, failed=True)

  async def test_a_failed_re_open_reports_failed_with_nothing_re_opened(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.asked(parked=1)
    self.fail(monkeypatch, "update_parked_messages")
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=[], expired_count=0, failed=True)

  async def test_a_failed_candidate_scan_leaves_every_row_parked(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.asked(parked=1)
    self.fail(monkeypatch, "read_parked_messages")
    assert await self.drain(linked) == DrainedParkedRows(reopened_ids=[], expired_count=0, failed=True)
    assert (linked.chat.looked_up, await markers(linked)) == ([], [PARKED])

  async def test_the_answer_stays_applied_when_the_drain_fails(self, linked: Linked, monkeypatch: pytest.MonkeyPatch) -> None:
    await linked.asked(parked=1)
    self.fail(monkeypatch, "update_parked_messages")
    applied = await choose(linked, 2)
    assert isinstance(applied, AppliedCompanyChoice)
    assert applied.staged_message_ids == []
    # The pin stands; the sweep retries the rows.
    assert (await current(linked)).company_id == linked.companies[1]
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM]

  async def test_the_sender_is_told_once_about_receipts_meta_refused(self, linked: Linked) -> None:
    parked = await linked.asked("idle", parked=4)
    await self.age(linked, parked[0], STAGED_MEDIA_MAX_AGE + timedelta(days=1))
    linked.chat.media["media-3"] = MediaNotFound(400, "Media lookup failed (400)")
    linked.chat.media["media-4"] = MediaNotFound(404, "Media lookup failed (404)")
    applied = await choose(linked, 2)
    assert isinstance(applied, AppliedCompanyChoice)
    assert applied.staged_message_ids == [parked[1]]
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM, Template.M20_RECEIPTS_EXPIRED]
    # One ancient row plus the two Meta refused, and no retention figure is promised.
    notice = linked.chat.sent[1].body
    assert "3" in notice
    assert "30 dagar" not in notice

  async def test_no_expiry_notice_when_meta_still_serves_everything(self, linked: Linked) -> None:
    await linked.asked("idle", parked=1)
    assert isinstance(await choose(linked, 2), AppliedCompanyChoice)
    assert linked.chat.templates() == [Template.M6_COMPANY_CONFIRM]


class TestTitles:
  def test_keeps_short_titles_and_cuts_long_ones_at_a_word_boundary(self) -> None:
    assert truncate_title("Bolag AB", 20) == "Bolag AB"
    assert truncate_title("Exempel Fastighetsförvaltning i Stockholm AB", 20) == "Exempel Fastighetsf…"
    assert truncate_title("Exempelbolaget Stockholm AB", 20) == "Exempelbolaget…"

  def test_passes_distinct_short_names_through_untouched(self) -> None:
    names = ["Bolag A AB", "Bolag B AB", "Bolag C AB"]
    assert unique_titles(names, 20) == names

  def test_disambiguates_identical_names_with_their_position(self) -> None:
    assert unique_titles(["Exempelbolaget AB", "Exempelbolaget AB"], 20) == ["Exempelbolaget AB 1", "Exempelbolaget AB 2"]

  def test_disambiguates_names_that_only_collide_after_truncation_within_the_limit(self) -> None:
    first, second = unique_titles(["Exempel Fastighetsförvaltning AB", "Exempel Fastighetsförvaltning Holding AB"], 20)
    assert max(js_length(first), js_length(second)) <= 20
    assert first.startswith("Exempel")
    assert second.startswith("Exempel")
    assert (first[-2:], second[-2:]) == (" 1", " 2")

  def test_a_case_only_difference_is_a_collision(self) -> None:
    assert unique_titles(["Bolag AB", "bolag ab", "Annat AB"], 24) == ["Bolag AB 1", "bolag ab 2", "Annat AB"]
