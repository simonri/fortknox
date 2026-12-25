"""Port of src/lib/receipt-hunt/__tests__/mail-intelligence.test.ts (20): the model reads mails and reports fields;
nothing it should not report (an id never offered, a filename not there, a negative total, a date that is not a date)
may reach the matcher. The AI service's structured call is faked, as the TS mocked getAiService.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from api.ai.call_limit import AI_CALL_LIMIT_MS, AiCallTimeoutError
from api.ai.types import GenerateStructuredRequest
from api.expenses.receipt_hunt import mail_intelligence
from api.expenses.receipt_hunt.mail_intelligence import MAIL_EXTRACTION_MIN_LIMIT_MS, extract_mail_documents, mail_extraction_limit_ms
from api.settings import settings
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class FakeAi:
  def __init__(self) -> None:
    self.calls: list[GenerateStructuredRequest] = []
    self.answer: Any = None

  def reply(self, value: Any) -> None:
    self.answer = value

  async def generate_structured(self, request: GenerateStructuredRequest) -> Any:
    self.calls.append(request)
    if isinstance(self.answer, BaseException):
      raise self.answer

    class Result:
      value = self.answer
      model = "eu.anthropic.claude-sonnet-5"

    return Result()


@pytest.fixture
def ai(monkeypatch: pytest.MonkeyPatch) -> FakeAi:
  fake = FakeAi()
  monkeypatch.setattr(mail_intelligence, "get_ai_service", lambda: fake)
  return fake


def candidate(**overrides: Any) -> dict[str, Any]:
  return {
    "messageId": "msg-1",
    "mailbox": "invoice@example.se",
    "subject": "Fwd: Your receipt from Anthropic, PBC",
    "from": "jakob@example.com",
    "receivedAt": "2026-08-01T10:00:00.000Z",
    "bodyText": "Vidarebefordrat meddelande Från: Anthropic, PBC Datum: mån 15 juni 2026 €180.00",
    "attachmentNames": ["Receipt-2066.pdf"],
    **overrides,
  }


def doc(**overrides: Any) -> dict[str, Any]:
  return {
    "message_id": "msg-1",
    "attachment_name": "Receipt-2066.pdf",
    "is_receipt": True,
    "vendor": "Anthropic, PBC",
    "date": "2026-06-15",
    "amount": 180,
    "currency": "eur",
    **overrides,
  }


class TestExtractMailDocuments:
  async def test_reports_the_fields_a_matcher_needs(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc()]})
    [out] = await extract_mail_documents([candidate()])
    assert out == {
      "messageId": "msg-1",
      "attachmentName": "Receipt-2066.pdf",
      "vendor": "Anthropic, PBC",
      "date": "2026-06-15",
      "amount": 180,
      "currency": "EUR",
    }

  async def test_takes_the_purchase_date_from_the_mail_not_the_forwarding_date(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc()]})
    [out] = await extract_mail_documents([candidate(receivedAt="2026-08-01T10:00:00.000Z")])
    assert out["date"] == "2026-06-15"

  async def test_drops_mail_that_is_not_an_underlag(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(is_receipt=False, vendor=None, amount=None)]})
    assert await extract_mail_documents([candidate()]) == []

  async def test_never_reports_a_message_id_it_was_not_given(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(message_id="invented")]})
    assert await extract_mail_documents([candidate()]) == []

  async def test_rejects_a_filename_that_is_not_on_the_message(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(attachment_name="ghost.pdf")]})
    assert await extract_mail_documents([candidate()]) == []

  async def test_treats_a_missing_amount_as_unknown_rather_than_as_zero(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(amount=None)]})
    [out] = await extract_mail_documents([candidate()])
    assert out["amount"] is None

  async def test_discards_a_non_positive_total_as_a_misread(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(amount=-180)]})
    [out] = await extract_mail_documents([candidate()])
    assert out["amount"] is None

  async def test_discards_a_date_that_is_not_a_date(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(date="juni 2026")]})
    [out] = await extract_mail_documents([candidate()])
    assert out["date"] is None

  async def test_reports_one_document_per_attachment_in_a_batch_forward(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(attachment_name="a.pdf", amount=162.02), doc(attachment_name="b.pdf", amount=425)]})
    out = await extract_mail_documents([candidate(attachmentNames=["a.pdf", "b.pdf"])])
    assert [d["amount"] for d in out] == [162.02, 425]

  async def test_refuses_to_guess_which_file_when_the_mail_carries_several(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(attachment_name=None)]})
    assert await extract_mail_documents([candidate(attachmentNames=["a.pdf", "b.pdf", "c.pdf"])]) == []

  async def test_still_accepts_a_body_only_receipt_where_there_is_nothing_to_choose(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc(attachment_name=None)]})
    assert len(await extract_mail_documents([candidate(attachmentNames=[])])) == 1

  async def test_accepts_an_array_the_model_sent_as_a_json_string(self, ai: FakeAi) -> None:
    ai.reply({"documents": json.dumps([doc()])})
    assert len(await extract_mail_documents([candidate()])) == 1

  async def test_reports_nothing_when_the_call_fails(self, ai: FakeAi) -> None:
    ai.reply(RuntimeError("bedrock timeout"))
    with capture_logs() as logs:
      assert await extract_mail_documents([candidate()]) == []
    assert [entry["log_level"] for entry in logs] == ["warning"]

  async def test_brings_a_limit_of_its_own_that_fits_its_8192_token_answer(self, ai: FakeAi) -> None:
    # The service default would cut a healthy call.
    ai.reply({"documents": [doc()]})
    await extract_mail_documents([candidate()])
    [request] = ai.calls
    assert request.max_tokens == 8192
    assert request.signal is not None
    assert MAIL_EXTRACTION_MIN_LIMIT_MS > 150_000
    assert mail_extraction_limit_ms() == MAIL_EXTRACTION_MIN_LIMIT_MS
    assert mail_extraction_limit_ms() > AI_CALL_LIMIT_MS

  async def test_takes_the_deployments_own_limit_when_it_is_longer(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "600")
    assert mail_extraction_limit_ms() == 600_000
    monkeypatch.setattr(settings, "AI_CALL_TIMEOUT_SECONDS", "60")
    assert mail_extraction_limit_ms() == MAIL_EXTRACTION_MIN_LIMIT_MS

  async def test_reports_a_batch_the_model_gave_no_answer_on_in_time_as_an_error(self, ai: FakeAi) -> None:
    # The same mails would be sent, and cut, every press.
    ai.reply(AiCallTimeoutError("call_limit", 180_000))
    with capture_logs() as logs:
      assert await extract_mail_documents([candidate()], "company-1") == []
    [entry] = logs
    assert entry["log_level"] == "error"
    assert "ran out of time" in entry["event"]
    assert (entry["mails"], entry["companyId"]) == (1, "company-1")

  async def test_only_warns_when_the_presss_own_time_ran_out_first(self, ai: FakeAi) -> None:
    # The next press starts with a whole budget.
    ai.reply(AiCallTimeoutError("run_deadline", 40_000))
    with capture_logs() as logs:
      assert await extract_mail_documents([candidate()], "company-1") == []
    [entry] = logs
    assert entry["log_level"] == "warning"
    assert "end of the press" in entry["event"]
    assert entry["mails"] == 1

  async def test_reports_its_own_limit_running_out_the_same_way(self, ai: FakeAi, monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []

    def fire_at_once(delay_ms: float, callback: Callable[[], None]) -> asyncio.TimerHandle:
      delays.append(delay_ms)
      return asyncio.get_running_loop().call_later(0, callback)

    async def hang(request: GenerateStructuredRequest) -> Any:
      answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
      assert request.signal is not None
      request.signal.add_event_listener(lambda: answer.set_exception(Exception("Request was aborted.")))
      return await answer

    monkeypatch.setattr(mail_intelligence, "_call_later", fire_at_once)
    monkeypatch.setattr(ai, "generate_structured", hang)
    with capture_logs() as logs:
      assert await extract_mail_documents([candidate()]) == []
    assert delays == [MAIL_EXTRACTION_MIN_LIMIT_MS]
    assert [entry["log_level"] for entry in logs] == ["error"]

  async def test_does_not_call_the_model_when_there_is_nothing_to_read(self, ai: FakeAi) -> None:
    assert await extract_mail_documents([]) == []
    assert ai.calls == []

  async def test_goes_through_the_metered_ai_service_labelled_with_the_company_it_read_for(self, ai: FakeAi) -> None:
    ai.reply({"documents": [doc()]})
    await extract_mail_documents([candidate()], "company-1")
    [request] = ai.calls
    assert request.tier == "extraction"
    assert request.meter is not None
    assert (request.meter.feature, request.meter.company_id) == ("receipt_hunt_mail", "company-1")
    assert request.schema.name == "documents_in_mail"
