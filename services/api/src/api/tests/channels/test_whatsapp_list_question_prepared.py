"""Port of src/extensions/general/whatsapp-inbox/__tests__/list-question-prepared.test.ts, on Postgres."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.mailer import brand_sender
from api.tests.channels.list_question_harness import Desk
from api.tests.channels.whatsapp_harness import PHONE, ago
from api.tests.fixtures.pg import insert_user
from api.whatsapp.list_question_replies import list_prepared_body, tell_list_prepared
from api.whatsapp.messages import Template
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

APP = "https://app.example.test"
SV_SENTENCE = "Jag har förberett bokföringen efter ditt svar. Den väntar på ditt godkännande i appen:"
EN_SENTENCE = "I have prepared the bookkeeping from your answer. It is waiting for your approval in the app:"


class TestTheMessageThatSaysTheBookkeepingIsPrepared:
  async def test_is_the_sentence_then_the_address_on_a_line_of_its_own(self) -> None:
    assert list_prepared_body(APP) == f"{SV_SENTENCE}\n{APP}/pending"
    assert list_prepared_body(APP, "en") == f"{EN_SENTENCE}\n{APP}/pending"

  async def test_joins_the_address_to_a_base_that_ends_in_a_slash(self) -> None:
    assert list_prepared_body(f"{APP}/") == f"{SV_SENTENCE}\n{APP}/pending"
    assert list_prepared_body(f"{APP}///", "en") == f"{EN_SENTENCE}\n{APP}/pending"

  async def test_has_its_own_message_id_shared_with_no_other(self) -> None:
    assert Template.M31_LIST_PREPARED == "m31_list_prepared"
    assert len({template.value for template in Template.__members__.values()}) == len(Template.__members__)


class Prepared:
  """A question answered in the chat, and the staged operations linked to it."""

  def __init__(self, desk: Desk, question: str) -> None:
    self.desk, self.question = desk, question
    self.operation = ""

  async def stage(self, *, minutes_ago: float = 2, status: str = "pending", company: str | None = None) -> str:
    desk = self.desk
    operation = await desk.chat.insert(
      "pending_operations",
      user_id=desk.linked.user,
      company_id=UUID(company or desk.company),
      operation_type="create_voucher",
      title="Hyra",
      status=status,
    )
    row = {"question_id": UUID(self.question), "operation_id": operation, "company_id": UUID(desk.company), "created_at": ago(minutes=minutes_ago)}
    await desk.chat.insert("company_question_operations", **row)
    return str(operation)

  async def restage(self, **over: Any) -> None:
    """Another operation in place of the first one."""
    await self.desk.session.execute(text("DELETE FROM company_question_operations"))
    self.operation = await self.stage(**over)

  async def tell(self, operation: str | None = None, *, question: str | None = None) -> None:
    about = {"company_id": self.desk.company, "question_id": question or self.question, "operation_id": operation or self.operation}
    await tell_list_prepared(self.desk.session, **about)

  async def told_before(self, *, template: str = Template.M31_LIST_PREPARED, question: str | None = None, **over: Any) -> None:
    row = {"direction": "outbound", "message_type": "text", "wamid": f"wamid.{uuid4()}", "raw_payload": {"template": template}}
    await self.desk.chat.insert("whatsapp_messages", **{**row, "correlation_id": UUID(question or self.question), **over})


@pytest_asyncio.fixture
async def prepared(desk: Desk) -> Prepared:
  async def base_url(company_id: UUID | str) -> str:
    assert str(company_id) == desk.company
    return APP

  desk.patch.setattr(brand_sender, "get_base_url_for_company", base_url)
  question = await desk.file()
  await desk.answered(question, answered_by=desk.linked.user, answered_via="whatsapp")
  await desk.conversation()
  staged = Prepared(desk, question)
  staged.operation = await staged.stage()
  return staged


class TestAStagedOperationLinkedToAQuestionAnsweredInTheChat:
  async def test_tells_the_person_who_answered_with_the_address_of_the_review_list(self, prepared: Prepared) -> None:
    before = await prepared.desk.linked.conversation_row()
    await prepared.tell()
    [message] = prepared.desk.chat.sent
    assert (message.kind, message.to, message.template, message.body) == ("text", PHONE, "m31_list_prepared", f"{SV_SENTENCE}\n{APP}/pending")
    link = await prepared.desk.link()
    assert (message.reply.sender_phone_hash, message.reply.phone_link_id, message.reply.conversation_id) == (link.phone_hash, link.id, before["id"])
    # The question, so that a second delivery of the event finds the message.
    assert str(message.reply.correlation_id) == prepared.question
    # It is not a question: nothing about the conversation is written.
    assert await prepared.desk.linked.conversation_row() == before

  async def test_reads_the_first_link_of_this_question_and_the_link_of_this_person(self, prepared: Prepared) -> None:
    # An older operation of another question, and a colleague's link, change nothing.
    other = Prepared(prepared.desk, await prepared.desk.file())
    await other.stage(minutes_ago=60)
    colleague = await insert_user(prepared.desk.session)
    await prepared.desk.chat.insert("whatsapp_phone_links", user_id=colleague, phone_hash="hash-2", phone_enc="enc", phone_masked="x", created_at=ago(days=9))
    await prepared.tell()
    assert [message.to for message in prepared.desk.chat.sent] == [PHONE]

  @pytest.mark.parametrize("status", ["committed", "committing", "rejected", "failed_partial"])
  async def test_sends_nothing_for_an_operation_that_no_longer_waits_for_approval(self, prepared: Prepared, status: str) -> None:
    await prepared.restage(status=status)
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_sends_nothing_for_an_operation_that_is_not_in_the_company(self, prepared: Prepared) -> None:
    await prepared.restage(company=prepared.desk.other)
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_sends_nothing_for_a_second_operation_of_the_same_question(self, prepared: Prepared) -> None:
    await prepared.tell(await prepared.stage(minutes_ago=1))
    assert prepared.desk.chat.sent == []
    # The first one is still told when its own event comes.
    await prepared.tell()
    assert len(prepared.desk.chat.sent) == 1

  async def test_sends_nothing_for_an_operation_that_is_not_linked(self, prepared: Prepared) -> None:
    await prepared.desk.session.execute(text("DELETE FROM company_question_operations"))
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_sends_nothing_a_second_time(self, prepared: Prepared) -> None:
    await prepared.told_before()
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_is_not_held_back_by_another_message_another_question_or_a_refused_send(self, prepared: Prepared) -> None:
    await prepared.told_before(template=Template.M24_LIST_ANSWERED)
    await prepared.told_before(question=str(uuid4()))
    await prepared.told_before(wamid=None, delivery_status="failed")
    await prepared.tell()
    assert len(prepared.desk.chat.sent) == 1

  @pytest.mark.parametrize(
    "row",
    [
      {"status": "closed", "close_reason": "settled", "answered_via": "claude"},
      {"status": "closed", "close_reason": "settled"},
      {"answered_via": "app"},
      {"answered_via": "claude"},
      {"answered_via": None},
      {"answered_by": None},
      {"status": "open", "answered_by": None, "answered_via": None, "answered_at": None},
    ],
    ids=["settled elsewhere", "settled by their own door", "in the app", "by an agent", "no door", "no person", "open again"],
  )
  async def test_sends_nothing_for_a_question_not_answered_in_the_chat(self, prepared: Prepared, row: dict[str, Any]) -> None:
    await prepared.desk.set_question(prepared.question, **row)
    reads = prepared.desk.watch_reads()
    await prepared.tell()
    # Nothing more is read once the question says no.
    assert (prepared.desk.chat.sent, len(reads)) == ([], 1)

  async def test_sends_nothing_for_a_question_that_is_missing_or_in_another_company(self, prepared: Prepared) -> None:
    await prepared.tell(question=str(uuid4()))
    foreign = await prepared.desk.file(company=prepared.desk.other)
    await prepared.desk.answered(foreign, answered_by=prepared.desk.linked.user, answered_via="whatsapp")
    await prepared.tell(question=foreign)
    assert prepared.desk.chat.sent == []

  @pytest.mark.parametrize("expires", [ago(minutes=1), None])
  async def test_sends_nothing_outside_the_service_window(self, prepared: Prepared, expires: Any) -> None:
    await prepared.desk.session.execute(text("UPDATE whatsapp_conversations SET service_window_expires_at = :at"), {"at": expires})
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  @pytest.mark.parametrize("why", ["paused", "revoked", "somebody else's", "no conversation", "no phone"])
  async def test_sends_nothing_without_a_link_and_a_conversation_to_send_in(self, prepared: Prepared, why: str) -> None:
    desk = prepared.desk
    if why == "no conversation":
      await desk.session.execute(text("DELETE FROM whatsapp_conversations"))
    else:
      changes: dict[str, Any] = {"paused": {"muted_at": ago()}, "revoked": {"revoked_at": ago()}, "no phone": {"phone_enc": ""}}
      await desk.set_link(**changes.get(why) or {"user_id": await insert_user(desk.session)})
    await prepared.tell()
    assert desk.chat.sent == []

  @pytest.mark.parametrize("role", ["viewer", "invoicer", None])
  async def test_sends_nothing_to_a_person_who_no_longer_keeps_the_books(self, prepared: Prepared, role: str | None) -> None:
    await prepared.desk.role(role)
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_reads_nothing_where_the_list_is_off_or_for_what_is_no_question_id(self, prepared: Prepared) -> None:
    reads = prepared.desk.watch_reads()
    await prepared.tell(question="not-an-id")
    prepared.desk.switch_on(prepared.desk.other)
    await prepared.tell()
    assert (reads, prepared.desk.chat.sent) == ([], [])

  @pytest.mark.parametrize(
    "read",
    ["read_question_ending", "read_first_linked_operation", "find_open_link_of_user", "find_conversation_of_link", "find_live_role", "find_notice"],
  )
  async def test_sends_nothing_and_does_not_raise_when_a_read_fails(self, prepared: Prepared, read: str) -> None:
    prepared.desk.unreadable(read)
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_does_not_raise_when_the_address_cannot_be_resolved(self, prepared: Prepared) -> None:
    prepared.desk.failing(brand_sender, "get_base_url_for_company")
    await prepared.tell()
    assert prepared.desk.chat.sent == []

  async def test_does_not_raise_when_the_send_fails(self, prepared: Prepared) -> None:
    async def network_down() -> None:
      raise RuntimeError("network down")

    prepared.desk.chat.on_send = network_down
    await prepared.tell()


class TestTheEventAtTheExtension:
  async def test_tells_the_first_operation_linked_and_nothing_for_the_second(self, prepared: Prepared) -> None:
    later = await prepared.stage(minutes_ago=1)
    for operation in (prepared.operation, later):
      await prepared.desk.event("company_question.prepared", prepared.question, operation_id=operation)
    assert prepared.desk.jobs == ["whatsapp.list_question_prepared"] * 2
    [message] = prepared.desk.chat.sent
    assert (message.to, message.template, str(message.reply.correlation_id)) == (PHONE, "m31_list_prepared", prepared.question)

  async def test_leaves_no_job_where_the_list_is_off(self, prepared: Prepared) -> None:
    prepared.desk.switch_on(prepared.desk.other)
    await prepared.desk.event("company_question.prepared", prepared.question, operation_id=prepared.operation)
    assert prepared.desk.jobs == []
