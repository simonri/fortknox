"""Port of src/lib/documents/inbox-extraction/__tests__/extract-invoice-fields.test.ts (70 cases), purchasing.api.03.

Accounted mocked the Bedrock SDK and asserted the Anthropic Messages request. The extraction now goes through the
real api.ai service to OpenRouter's chat-completions API, served by tests/platform/ai_fakes.FakeBackend, so each case
asserts the OpenAI-format literal carrying the same content: an image part, a file part, the cached system block, the
max_tokens cap. A stop at max_tokens is `finish_reason: length`; a thrown SDK call is an exception from the transport.
"Missing AWS credentials" is the unconfigured deployment (no OpenRouter key). sharp is Pillow behind
documents.read.image.fit_image_for_model: the cases that installed a working sharp chain replace it; the default
(failing) chain is the real decoder failing on bytes that are not an image.
"""

import asyncio
import base64
import io
import json
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from api.ai.config import read_ai_config
from api.ai.json import extract_json_object
from api.ai.meter import AiUsageRow, with_metering
from api.ai.service import ChatCompletionsService
from api.common.abort import AbortController, AbortSignal
from api.common.zod import ZodValidationError
from api.documents.read import image as image_module
from api.documents.read.image import FittedImage
from api.settings import settings
from api.supplier_invoices import extract_invoice_fields as module
from api.supplier_invoices.extract_invoice_fields import (
  EXTRACTION_DEADLINE_MS,
  drop_malformed_vat_number,
  empty_result,
  extract_invoice_fields,
  parse_agent_extraction_schema,
  parse_extraction_schema,
  strip_own_company_as_supplier,
)
from api.supplier_invoices.service import fetch_own_company_identity
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

VALID_RESULT: dict[str, Any] = {
  "supplier": {
    "name": "Anthropic, PBC",
    "orgNumber": None,
    "vatNumber": None,
    "address": "548 Market Street, San Francisco, CA 94104",
    "bankgiro": None,
    "plusgiro": None,
    "iban": None,
    "bic": None,
  },
  "invoice": {"invoiceNumber": "06655767-0007", "invoiceDate": "2026-02-13", "dueDate": None, "paymentReference": None, "currency": "USD"},
  "lineItems": [{"description": "One-time credit purchase", "quantity": 1, "unitPrice": 5, "lineTotal": 5, "vatRate": 25, "accountSuggestion": None}],
  "totals": {"subtotal": 5, "vatAmount": 1.25, "total": 6.25},
  "vatBreakdown": [{"rate": 25, "base": 5, "amount": 1.25}],
}

STRIPPED_SUPPLIER = {"name": None, "orgNumber": None, "vatNumber": None, "address": None, "bankgiro": None, "plusgiro": None, "iban": None, "bic": None}
OWN = {"orgNumber": "556677-8899", "name": "Testbrand AB"}


def stringify(value: Any) -> str:
  return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def answer(value: str | dict[str, Any], *, finish_reason: str = "stop") -> dict[str, Any]:
  return text_completion(value if isinstance(value, str) else stringify(value), finish_reason=finish_reason)


async def _no_record(_: AiUsageRow) -> None:
  return None


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeBackend]:
  with clean_ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-v1-example")
    fake = FakeBackend()
    monkeypatch.setattr(module, "get_ai_service", lambda: with_metering(ChatCompletionsService(read_ai_config(), fake.factory), _no_record))
    yield fake


class SharpFake:
  """The working sharp chain a case installs: records each call, answers the converted bytes."""

  def __init__(self, output: bytes) -> None:
    self.output = output
    self.calls: list[tuple[bytes, str]] = []

  async def __call__(self, data: bytes, mime_type: str) -> FittedImage:
    self.calls.append((data, mime_type))
    return FittedImage(data=self.output, media_type="image/jpeg")


def install_sharp(monkeypatch: pytest.MonkeyPatch, output: bytes) -> SharpFake:
  fake = SharpFake(output)
  monkeypatch.setattr(module, "fit_image_for_model", fake)
  return fake


def user_content(backend: FakeBackend, index: int = 0) -> list[dict[str, Any]]:
  return backend.bodies[index]["messages"][1]["content"]


async def extract(
  file_name: str = "f.pdf",
  mime_type: str = "application/pdf",
  buffer: bytes = b"%PDF",
  own_company: dict[str, Any] | None = None,
  email_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
  return await extract_invoice_fields(buffer=buffer, mime_type=mime_type, file_name=file_name, own_company=own_company, email_context=email_context)


def system_of(backend: FakeBackend, index: int = 0) -> str:
  content = backend.bodies[index]["messages"][0]["content"]
  return content if isinstance(content, str) else "\n".join(block["text"] for block in content)


# A billing service printed "Date 11/7/26" month first; read day first with nothing to say otherwise, the invoice landed
# four months early (crm#1749).
MAIL = {"subject": "Payment details for your purchase on Nov 7, 2026", "receivedAt": "2026-11-07T07:41:00Z"}


async def read_with(backend: FakeBackend, invoice_date: str, email_context: dict[str, Any] | None = None) -> str:
  backend.queue(answer({**VALID_RESULT, "invoice": {**VALID_RESULT["invoice"], "invoiceDate": invoice_date}}))
  return (await extract("invoice.pdf", email_context=email_context))["data"]["invoice"]["invoiceDate"]


@pytest.mark.asyncio
class TestExtractInvoiceFields:
  async def test_returns_empty_result_for_unsupported_mime_type_heic(self, backend: FakeBackend) -> None:
    out = await extract("photo.heic", "image/heic", b"")
    assert out["rawText"] is None
    assert out["data"]["totals"]["total"] is None
    assert out["data"]["supplier"]["name"] is None
    assert backend.requests == []

  async def test_returns_empty_result_and_skips_api_when_credentials_are_missing(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    out = await extract()
    assert out["data"]["totals"]["total"] is None
    assert out["skipped"] == "ai_unconfigured"
    assert backend.requests == []

  async def test_parses_a_valid_ai_response_into_invoice_extraction_result(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    out = await extract("anthropic-receipt.pdf")
    data = out["data"]
    assert "Anthropic" in out["rawText"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert data["invoice"]["currency"] == "USD"
    assert data["invoice"]["invoiceNumber"] == "06655767-0007"
    assert data["totals"]["total"] == 6.25
    assert len(data["vatBreakdown"]) == 1
    assert len(data["lineItems"]) == 1
    assert data["confidence"] == 1

  async def test_promotes_a_single_prominent_amount_into_the_editable_total(self, backend: FakeBackend) -> None:
    # Zero amounts are noise ("Totalt månadspris: 0 kr"): exactly one meaningful figure, which becomes TOTALT.
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "other",
          "supplier": {**VALID_RESULT["supplier"], "name": "SEB"},
          "invoice": {**VALID_RESULT["invoice"], "invoiceNumber": None, "currency": "SEK"},
          "lineItems": [],
          "totals": {"subtotal": None, "vatAmount": None, "total": None},
          "vatBreakdown": [],
          "prominentAmounts": [{"amount": 0, "label": "Totalt månadspris"}, {"amount": 2500, "label": "Anslutnings-/Engångspris"}],
        }
      )
    )
    data = (await extract("affarsavtal.pdf"))["data"]
    assert data["totals"]["total"] == 2500
    assert data["totalSource"] == "prominent"
    # The source list is preserved: matching demotes the promoted total back through it.
    assert data["prominentAmounts"] == [{"amount": 0, "label": "Totalt månadspris"}, {"amount": 2500, "label": "Anslutnings-/Engångspris"}]

  async def test_does_not_promote_when_the_document_shows_several_distinct_amounts(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "government_letter",
          "lineItems": [],
          "totals": {"subtotal": None, "vatAmount": None, "total": None},
          "vatBreakdown": [],
          "prominentAmounts": [{"amount": 4568, "label": "Arbetsgivaravgift"}, {"amount": 8151, "label": "Skatt"}],
        }
      )
    )
    data = (await extract("agi-besked.pdf"))["data"]
    assert data["totals"]["total"] is None
    assert "totalSource" not in data

  async def test_never_promotes_on_invoices_or_receipts(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "receipt",
          "totals": {"subtotal": None, "vatAmount": None, "total": None},
          "prominentAmounts": [{"amount": 999, "label": "Pris"}],
        }
      )
    )
    data = (await extract("kvitto.pdf"))["data"]
    assert data["totals"]["total"] is None
    assert "totalSource" not in data

  async def test_degrades_a_hallucinated_prominent_amounts_shape_to_an_empty_list(self, backend: FakeBackend) -> None:
    backend.queue(answer({**VALID_RESULT, "prominentAmounts": [{"amount": "tjugofemtusen"}]}))
    data = (await extract())["data"]
    assert data["totals"]["total"] == 6.25
    assert data["prominentAmounts"] == []

  async def test_validates_a_cached_raw_output_from_before_prominent_amounts_existed(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    data = (await extract())["data"]
    assert data["totals"]["total"] == 6.25
    assert "prominentAmounts" not in data

  async def test_sends_image_content_for_an_image_upload(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    await extract("photo.jpg", "image/jpeg", b"JPEG")
    part = user_content(backend)[0]
    assert part["type"] == "image_url"
    assert part["image_url"]["url"].startswith("data:image/jpeg;base64,")

  async def test_tells_the_model_that_a_receipt_carries_its_purchase_date_in_invoice_date(self, backend: FakeBackend) -> None:
    # Pin the receipt rule so a prompt edit cannot silently drop it again (receipts lost invoiceDate on 46%).
    backend.queue(answer(VALID_RESULT))
    await extract("kvitto.jpg", "image/jpeg", b"JPEG")
    system = system_of(backend)
    assert '"invoiceDate": string | null,      // ISO date YYYY-MM-DD: the invoice date, or on a receipt the purchase date printed on it' in system
    assert "- invoiceDate on receipts: the purchase date printed on the receipt" in system
    assert "The field is NOT invoice-only" in system

  async def test_tells_the_model_that_line_total_excludes_vat_and_how_to_convert_a_line_printed_incl_vat(self, backend: FakeBackend) -> None:
    # Feedback seq 983757: every consumer reads lineTotal as the net.
    backend.queue(answer(VALID_RESULT))
    await extract("faktura.pdf")
    system = system_of(backend)
    assert '"lineTotal": number,              // the line amount EXCLUDING VAT' in system
    assert "- lineItems amounts: lineTotal and unitPrice are ALWAYS excluding VAT" in system
    assert "Never put an amount including VAT in lineTotal." in system

  async def test_tells_the_model_which_swedish_labels_mean_the_due_date(self, backend: FakeBackend) -> None:
    # crm#1610: "Oss tillhanda: 25-11-2026" came back with no due date.
    backend.queue(answer(VALID_RESULT))
    await extract("faktura.pdf")
    system = system_of(backend)
    assert '"dueDate": string | null,          // ISO date YYYY-MM-DD: when payment is due, see the dueDate rule' in system
    assert "- dueDate: the date the payment must reach the seller" in system
    for label in ("Förfallodatum", "Oss tillhanda", "Oss tillhanda senast", "Betalas senast", "Att betala senast"):
      assert f'"{label}"' in system
    assert "25-11-2026, 25.11.2026 and 25/11/2026 are all 2026-11-25" in system

  # ── The email the document arrived with (crm#1749) ──

  async def test_gives_the_model_the_received_day_and_the_subject_after_the_document(self, backend: FakeBackend) -> None:
    await read_with(backend, "2026-11-07", MAIL)
    await read_with(backend, "2026-11-07")
    tail = user_content(backend)[-1]
    assert tail["type"] == "text"
    assert "The mail reached the inbox on 2026-11-07." in tail["text"]
    assert '"Payment details for your purchase on Nov 7, 2026"' in tail["text"]
    assert tail["text"].endswith("Extract the fields per the schema. JSON only.")
    # Without a mail the request is the one it always was.
    assert user_content(backend, 1)[-1]["text"] == "Extract the fields per the schema. JSON only."
    # One cacheable system prompt for both, the same model and budget.
    with_mail, without = backend.bodies
    assert system_of(backend) == system_of(backend, 1)
    assert (with_mail["max_tokens"], with_mail["model"]) == (without["max_tokens"], without["model"])

  async def test_tells_the_model_how_to_settle_a_numeric_date_that_reads_both_ways(self, backend: FakeBackend) -> None:
    await read_with(backend, "2026-11-07", MAIL)
    system = system_of(backend)
    assert "- Ambiguous numeric dates: in a numeric date like 03/11/2026 or 11/7/26" in system
    assert "an invoice or receipt date is never after the day the mail arrived" in system
    assert "Only when none of these settles it, read day first as the dueDate rule says." in system

  async def test_reads_an_ambiguous_date_as_march_when_the_mail_arrived_in_march(self, backend: FakeBackend) -> None:
    assert await read_with(backend, "2026-11-03", {"receivedAt": "2026-03-12T08:00:00Z"}) == "2026-03-11"

  async def test_reads_the_same_date_as_november_when_the_mail_arrived_in_november(self, backend: FakeBackend) -> None:
    assert await read_with(backend, "2026-11-03", {"receivedAt": "2026-11-05T08:00:00Z"}) == "2026-11-03"

  async def test_leaves_a_date_that_reads_only_one_way_as_the_model_read_it(self, backend: FakeBackend) -> None:
    assert await read_with(backend, "2026-11-25", {"receivedAt": "2026-03-12T08:00:00Z"}) == "2026-11-25"

  async def test_reads_as_today_without_an_email(self, backend: FakeBackend) -> None:
    assert await read_with(backend, "2026-11-03") == "2026-11-03"
    assert await read_with(backend, "2026-11-03", {"subject": "Invoice", "receivedAt": None}) == "2026-11-03"

  async def test_tells_the_model_to_keep_a_hyphen_at_a_line_break_inside_an_identifier(self, backend: FakeBackend) -> None:
    # Agent feedback seq 936092: the hyphen was dropped as word hyphenation.
    backend.queue(answer(VALID_RESULT))
    await extract("invoice.pdf")
    system = system_of(backend)
    assert "KEEP a hyphen printed at the end of the first line" in system
    assert "never word hyphenation" in system

  async def test_sends_document_content_for_a_pdf_upload(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    await extract("invoice.pdf")
    part = user_content(backend)[0]
    assert part["type"] == "file"
    assert part["file"]["file_data"].startswith("data:application/pdf;base64,")

  async def test_returns_empty_result_when_ai_response_is_not_valid_json(self, backend: FakeBackend) -> None:
    backend.queue(answer("Sorry, I cannot read this PDF."))
    out = await extract()
    assert out["rawText"] == "Sorry, I cannot read this PDF."
    assert out["data"]["totals"]["total"] is None
    assert out["data"]["supplier"]["name"] is None

  # ── Fenced / prefixed model output (Sonnet 5 regression, 2026-08) ──

  async def test_parses_a_response_wrapped_in_json_fences(self, backend: FakeBackend) -> None:
    backend.queue(answer("```json\n" + stringify(VALID_RESULT) + "\n```"))
    data = (await extract("kvitto.pdf"))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert data["totals"]["total"] == 6.25
    assert data["confidence"] == 1

  async def test_parses_a_response_wrapped_in_bare_fences(self, backend: FakeBackend) -> None:
    backend.queue(answer("```\n" + stringify(VALID_RESULT) + "\n```"))
    data = (await extract("kvitto.pdf"))["data"]
    assert data["totals"]["total"] == 6.25
    assert data["confidence"] == 1

  async def test_parses_a_response_with_prose_before_and_after_the_json_object(self, backend: FakeBackend) -> None:
    backend.queue(answer("Here is the extracted data:\n```json\n" + stringify(VALID_RESULT) + "\n```\nLet me know if you need anything else."))
    data = (await extract("kvitto.pdf"))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert data["confidence"] == 1

  async def test_parses_json_when_the_surrounding_prose_itself_contains_braces(self, backend: FakeBackend) -> None:
    backend.queue(answer("Note: fields use the shape {field: value}.\n```json\n" + stringify(VALID_RESULT) + "\n```\nAnything unclear {just ask}."))
    data = (await extract("kvitto.pdf"))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert data["totals"]["total"] == 6.25
    assert data["confidence"] == 1

  async def test_handles_braces_inside_json_string_values_without_ending_the_object_early(self, backend: FakeBackend) -> None:
    backend.queue(answer("```json\n" + stringify({**VALID_RESULT, "supplier": {**VALID_RESULT["supplier"], "address": 'Suite {B}, "Main" St 1'}}) + "\n```"))
    data = (await extract("kvitto.pdf"))["data"]
    assert data["supplier"]["address"] == 'Suite {B}, "Main" St 1'
    assert data["confidence"] == 1

  async def test_stays_bounded_on_pathological_brace_laden_input_and_falls_through_unchanged(self, backend: FakeBackend) -> None:
    # 100k unclosed braces: the attempt cap makes the helper bail fast and return the input. Uncapped, the scan is
    # quadratic (~5e9 steps, minutes); capped it takes ~0.3 s, and up to ~1.2 s under CI's coverage tracing and
    # parallel load, so the TS's 1 s bound is 5 s here: still far below the quadratic case.
    pathological = "{" * 100_000
    started = time.perf_counter()
    assert extract_json_object(pathological) == pathological
    assert time.perf_counter() - started < 5.0

    backend.queue(answer(pathological))
    data = (await extract())["data"]
    assert data["totals"]["total"] is None
    assert data["confidence"] == 0

  async def test_skips_scanning_entirely_for_oversized_input(self) -> None:
    oversized = "x" * (300 * 1024) + stringify(VALID_RESULT)
    assert extract_json_object(oversized) == oversized

  # ── Deadline (2026-10-26: a provider call that never answered) ──

  async def test_gives_the_reading_one_deadline_both_calls_carry_the_same_signal(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    deadlines: list[float] = []
    signal = AbortController().signal
    seen: list[AbortSignal | None] = []
    service = module.get_ai_service()

    class Spy:
      async def extract_from_document(self, request: Any) -> Any:
        seen.append(request.signal)
        return await service.extract_from_document(request)

    def timeout(ms: float) -> AbortSignal:
      deadlines.append(ms)
      return signal

    monkeypatch.setattr(module, "get_ai_service", Spy)
    monkeypatch.setattr(AbortSignal, "timeout", staticmethod(timeout))
    backend.queue(answer(stringify(VALID_RESULT)[:40], finish_reason="length"), answer(VALID_RESULT))
    await extract()
    assert deadlines == [EXTRACTION_DEADLINE_MS]
    assert EXTRACTION_DEADLINE_MS < 300_000
    assert len(seen) == 2
    assert all(s is signal for s in seen)

  async def test_ends_a_reading_that_never_answers_at_the_deadline_with_no_reading(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    deadline = AbortController()
    monkeypatch.setattr(AbortSignal, "timeout", staticmethod(lambda _ms: deadline.signal))
    called = asyncio.Event()

    async def never(_request: httpx.Request) -> httpx.Response:
      called.set()
      await asyncio.Event().wait()
      raise AssertionError("unreachable")

    transport = httpx.MockTransport(never)
    service = ChatCompletionsService(read_ai_config(), lambda base_url, headers: httpx.AsyncClient(transport=transport, base_url=base_url, headers=headers))
    monkeypatch.setattr(module, "get_ai_service", lambda: service)
    pending = asyncio.create_task(extract())
    await asyncio.wait_for(called.wait(), 5)
    deadline.abort()
    out = await asyncio.wait_for(pending, 5)
    assert out["rawText"] is None
    assert out["data"]["totals"]["total"] is None
    assert out["data"]["confidence"] == 0
    # A provider that stopped answering, not an unreadable document.
    assert out["failure"] == "provider_unavailable"

  # ── max_tokens truncation retry (2026-08) ──

  async def test_retries_once_with_a_doubled_cap_when_the_output_was_truncated_at_max_tokens(self, backend: FakeBackend) -> None:
    backend.queue(answer(stringify(VALID_RESULT)[:40], finish_reason="length"), answer(VALID_RESULT))
    data = (await extract("many-line-items.pdf"))["data"]
    assert len(backend.requests) == 2
    first_max = backend.bodies[0]["max_tokens"]
    assert backend.bodies[1]["max_tokens"] == first_max * 2
    assert data["totals"]["total"] == 6.25
    assert data["confidence"] == 1

  async def test_falls_back_to_the_empty_result_when_the_retry_is_truncated_too(self, backend: FakeBackend) -> None:
    backend.queue(
      answer('{"lineItems":[{"desc', finish_reason="length"),
      answer('{"lineItems":[{"description":"still cut', finish_reason="length"),
    )
    out = await extract("many-line-items.pdf")
    assert len(backend.requests) == 2
    assert out["rawText"] == '{"lineItems":[{"description":"still cut'
    assert out["data"]["totals"]["total"] is None
    assert out["data"]["confidence"] == 0

  async def test_keeps_the_first_response_when_the_retry_call_itself_throws(self, backend: FakeBackend) -> None:
    # The truncated first answer happens to be complete valid JSON; a throttled retry must not discard it.
    backend.queue(answer(VALID_RESULT, finish_reason="length"), RuntimeError("throttled"))
    out = await extract("many-line-items.pdf")
    assert len(backend.requests) == 2
    assert out["rawText"] == stringify(VALID_RESULT)
    assert out["data"]["totals"]["total"] == 6.25
    assert out["data"]["confidence"] == 1

  async def test_does_not_retry_when_the_answer_completed_under_the_cap(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    await extract("kvitto.pdf")
    assert len(backend.requests) == 1

  async def test_returns_empty_result_when_ai_response_fails_schema_validation(self, backend: FakeBackend) -> None:
    backend.queue(answer({"supplier": {"name": "X"}}))
    data = (await extract())["data"]
    assert data["totals"]["total"] is None
    assert data["supplier"]["name"] is None

  async def test_returns_empty_result_when_the_model_call_throws(self, backend: FakeBackend) -> None:
    backend.queue(RuntimeError("throttled"))
    out = await extract()
    assert out["rawText"] is None
    assert out["data"]["totals"]["total"] is None

  # ── Failure classification (2026-10-26 Bedrock 503 outage) ──

  async def test_marks_a_503_as_the_provider_being_unavailable(self, backend: FakeBackend) -> None:
    backend.status = 503
    backend.queue({"error": {"message": "Bedrock is unable to process your request."}})
    out = await extract()
    assert out["failure"] == "provider_unavailable"
    assert out["rawText"] is None
    assert out["data"]["totals"]["total"] is None
    assert "skipped" not in out

  async def test_marks_a_refused_document_400_as_an_error(self, backend: FakeBackend) -> None:
    backend.status = 400
    backend.queue({"error": {"type": "invalid_request_error", "message": "The PDF specified was not valid."}})
    assert (await extract())["failure"] == "error"

  async def test_marks_an_answer_that_does_not_parse_as_an_error_whatever_it_says(self, backend: FakeBackend) -> None:
    backend.queue(answer("Bedrock is unable to process your request."))
    out = await extract()
    assert out["rawText"] == "Bedrock is unable to process your request."
    assert out["failure"] == "error"

  async def test_sets_no_failure_on_a_reading_or_a_skip(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    assert "failure" not in await extract()
    skipped = await extract("f.zip", "application/zip", b"")
    assert skipped["skipped"] == "unsupported_media"
    assert "failure" not in skipped

  async def test_forces_account_suggestion_to_null_even_if_the_model_returns_a_value(self, backend: FakeBackend) -> None:
    backend.queue(answer({**VALID_RESULT, "lineItems": [{**VALID_RESULT["lineItems"][0], "accountSuggestion": "5410"}]}))
    data = (await extract())["data"]
    assert data["lineItems"][0]["accountSuggestion"] is None

  # ── Receipt-aware classification fields (2026-08) ──

  async def test_parses_the_classification_fields_when_the_model_returns_them(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "receipt",
          "merchantCategory": "restaurant",
          "legibility": "good",
          "purchaseTime": "12:41",
          "payment": {"method": "card", "cardLast4": "1234"},
          "totals": {**VALID_RESULT["totals"], "roundingAmount": -0.25},
        }
      )
    )
    data = (await extract("kvitto.pdf"))["data"]
    assert data["documentKind"] == "receipt"
    assert data["merchantCategory"] == "restaurant"
    assert data["legibility"] == "good"
    assert data["purchaseTime"] == "12:41"
    assert data["payment"] == {"method": "card", "cardLast4": "1234"}
    assert data["totals"]["roundingAmount"] == -0.25

  async def test_reads_a_credit_note_as_one_with_the_invoice_number_it_credits(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "credit_note",
          "invoice": {**VALID_RESULT["invoice"], "invoiceNumber": "K-778", "creditedInvoiceNumber": "10234"},
          "lineItems": [{**VALID_RESULT["lineItems"][0], "lineTotal": -5}],
          "totals": {"subtotal": -5, "vatAmount": -1.25, "total": -6.25},
        }
      )
    )
    data = (await extract("kreditfaktura.pdf"))["data"]
    assert data["documentKind"] == "credit_note"
    assert data["invoice"]["creditedInvoiceNumber"] == "10234"
    assert data["invoice"]["invoiceNumber"] == "K-778"
    assert data["totals"]["total"] == -6.25

  async def test_degrades_a_malformed_credited_invoice_number_to_null_instead_of_failing_the_parse(self, backend: FakeBackend) -> None:
    backend.queue(answer({**VALID_RESULT, "invoice": {**VALID_RESULT["invoice"], "creditedInvoiceNumber": 10234}}))
    data = (await extract("kreditfaktura.pdf"))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert data["invoice"]["creditedInvoiceNumber"] is None

  async def test_still_parses_cached_outputs_from_before_the_classification_fields_existed(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    data = (await extract("old.pdf"))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"
    assert "documentKind" not in data

  async def test_degrades_hallucinated_classification_values_to_null_instead_of_failing_the_parse(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "parking_ticket",
          "merchantCategory": "nightclub",
          "legibility": "excellent",
          "purchaseTime": "25:99",
          "payment": {"method": "bitcoin", "cardLast4": "abcd"},
          "totals": {**VALID_RESULT["totals"], "roundingAmount": "noll"},
        }
      )
    )
    data = (await extract("kvitto.pdf"))["data"]
    assert data["totals"]["total"] == 6.25
    assert data["documentKind"] is None
    assert data["merchantCategory"] is None
    assert data["legibility"] is None
    assert data["purchaseTime"] is None
    assert data["payment"] == {"method": None, "cardLast4": None}
    assert data["totals"]["roundingAmount"] is None

  # ── Image normalization (HEIC transcode + oversized downscale) ──

  async def test_transcodes_heic_to_jpeg_and_extracts_when_the_decoder_can(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    converted = b"converted-jpeg-bytes"
    install_sharp(monkeypatch, converted)
    backend.queue(answer(VALID_RESULT))
    data = (await extract("photo.heic", "image/heic", b"heic-bytes"))["data"]
    assert len(backend.requests) == 1
    assert user_content(backend)[0]["image_url"]["url"] == f"data:image/jpeg;base64,{base64.b64encode(converted).decode()}"
    assert data["supplier"]["name"] == "Anthropic, PBC"

  async def test_reads_a_heic_photo_through_the_heic_decoder_when_the_image_library_cannot(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    decoded, fitted = b"decoded-jpeg", b"fitted-jpeg"
    fitted_from: list[bytes] = []

    def fit(data: bytes) -> bytes:
      fitted_from.append(data)
      if data != decoded:
        raise OSError("heif: unsupported")
      return fitted

    async def decode(data: bytes) -> bytes:
      assert data == b"heic-bytes"
      return decoded

    monkeypatch.setattr(image_module, "_fit", fit)
    monkeypatch.setattr(image_module, "decode_heic_to_jpeg", decode)
    backend.queue(answer(VALID_RESULT))
    data = (await extract("photo.heic", "image/heic", b"heic-bytes"))["data"]
    assert fitted_from == [b"heic-bytes", decoded]
    assert user_content(backend)[0]["image_url"]["url"] == f"data:image/jpeg;base64,{base64.b64encode(fitted).decode()}"
    assert data["supplier"]["name"] == "Anthropic, PBC"

  async def test_downscales_oversized_jpegs_before_sending_to_the_model(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    converted = b"downscaled-jpeg"
    sharp = install_sharp(monkeypatch, converted)
    backend.queue(answer(VALID_RESULT))
    await extract("big-photo.jpg", "image/jpeg", b"\x01" * (5 * 1024 * 1024))
    assert len(sharp.calls) == 1
    assert user_content(backend)[0]["image_url"]["url"] == f"data:image/jpeg;base64,{base64.b64encode(converted).decode()}"

  async def test_keeps_the_original_buffer_when_downscaling_an_oversized_image_fails(self, backend: FakeBackend) -> None:
    # Five megabytes of 0x01 are no image: the real decoder fails and the original buffer is still attempted.
    original = b"\x01" * (5 * 1024 * 1024)
    backend.queue(answer(VALID_RESULT))
    await extract("big-photo.jpg", "image/jpeg", original)
    assert len(backend.requests) == 1
    assert user_content(backend)[0]["image_url"]["url"] == f"data:image/jpeg;base64,{base64.b64encode(original).decode()}"

  # ── Own-company-as-supplier guard (2026-08) ──

  async def test_strips_the_supplier_when_the_model_extracted_the_receiving_company_itself(self, backend: FakeBackend) -> None:
    backend.queue(
      answer(
        {
          **VALID_RESULT,
          "documentKind": "other",
          "supplier": {**STRIPPED_SUPPLIER, "name": "Testbrand AB", "orgNumber": "5566778899", "address": "Provgatan 1, 111 11 Teststad"},
        }
      )
    )
    data = (await extract("affarsavtal.pdf", own_company=OWN))["data"]
    assert data["supplier"] == STRIPPED_SUPPLIER
    assert data["totals"]["total"] == 6.25

  async def test_still_strips_the_own_company_on_the_image_normalization_path(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    # The normalization rebuilds the input for photographed documents; the own company must survive it.
    install_sharp(monkeypatch, b"converted-jpeg")
    backend.queue(answer({**VALID_RESULT, "supplier": {**VALID_RESULT["supplier"], "name": "Testbrand AB", "orgNumber": "5566778899"}}))
    data = (await extract("photo-of-avtal.jpg", "image/jpeg", b"\x01" * (5 * 1024 * 1024), own_company=OWN))["data"]
    assert data["supplier"]["name"] is None
    assert data["supplier"]["orgNumber"] is None

  async def test_leaves_a_genuine_supplier_untouched_when_own_company_is_passed(self, backend: FakeBackend) -> None:
    backend.queue(answer(VALID_RESULT))
    data = (await extract("invoice.pdf", own_company=OWN))["data"]
    assert data["supplier"]["name"] == "Anthropic, PBC"

  async def test_sends_a_normal_sized_image_as_it_is(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    def never(_data: bytes) -> bytes:
      raise AssertionError("fitted a normal-sized image")

    monkeypatch.setattr(image_module, "_fit", never)
    photo = png(300, 400)
    backend.queue(answer(VALID_RESULT))
    await extract("photo.png", "image/png", photo)
    assert user_content(backend)[0]["image_url"]["url"] == f"data:image/png;base64,{base64.b64encode(photo).decode()}"

  async def test_fits_a_small_image_with_a_side_over_the_model_limit(self, backend: FakeBackend) -> None:
    # A long receipt strip: the model refuses a side over 8000 px however small the file.
    backend.queue(answer(VALID_RESULT))
    await extract("kvitto.png", "image/png", png(1170, 9000))
    url = user_content(backend)[0]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as sent:
      assert max(sent.size) == 2000


def png(width: int, height: int) -> bytes:
  out = io.BytesIO()
  Image.new("RGB", (width, height), (255, 255, 255)).save(out, format="PNG")
  return out.getvalue()


def with_supplier(**supplier: Any) -> dict[str, Any]:
  base = empty_result()
  return {**base, "supplier": {**base["supplier"], **supplier}}


class TestStripOwnCompanyAsSupplier:
  def test_matches_the_org_number_across_hyphen_and_12_digit_variants(self) -> None:
    for extracted in ["5566778899", "556677-8899", "165566778899", "16556677-8899"]:
      result = strip_own_company_as_supplier(with_supplier(name="Något AB", orgNumber=extracted), OWN)
      assert result["supplier"] == STRIPPED_SUPPLIER, f"orgNumber {extracted}"

  def test_matches_the_derived_swedish_vat_number(self) -> None:
    for vat in ["SE556677889901", "556677889901", "SE 556677-8899 01"]:
      result = strip_own_company_as_supplier(with_supplier(name="Något AB", vatNumber=vat), OWN)
      assert result["supplier"] == STRIPPED_SUPPLIER, f"vatNumber {vat}"

  def test_matches_the_exact_company_name_case_insensitively(self) -> None:
    assert strip_own_company_as_supplier(with_supplier(name="  testbrand ab "), OWN)["supplier"] == STRIPPED_SUPPLIER

  def test_matches_a_personnummer_form_own_org_number_enskild_firma(self) -> None:
    result = strip_own_company_as_supplier(with_supplier(name="Firma X", orgNumber="550505-5566"), {"orgNumber": "195505055566", "name": "Firma X Enskild"})
    assert result["supplier"] == STRIPPED_SUPPLIER

  def test_lets_a_provably_different_org_number_outvote_a_name_coincidence(self) -> None:
    supplier = {**STRIPPED_SUPPLIER, "name": "Testbrand AB", "orgNumber": "5029032081"}
    assert strip_own_company_as_supplier(with_supplier(**supplier), OWN)["supplier"] == supplier

  def test_leaves_a_different_supplier_alone(self) -> None:
    supplier = {**STRIPPED_SUPPLIER, "name": "SEB", "orgNumber": "5029032081"}
    assert strip_own_company_as_supplier(with_supplier(**supplier), OWN)["supplier"] == supplier

  def test_never_matches_on_an_empty_own_identity(self) -> None:
    result = strip_own_company_as_supplier(with_supplier(name="Något AB", orgNumber=None), {"orgNumber": None, "name": None})
    assert result["supplier"]["name"] == "Något AB"

  def test_is_a_no_op_without_own_company(self) -> None:
    data = with_supplier(name="Testbrand AB", orgNumber="5566778899")
    assert strip_own_company_as_supplier(data, None) is data

  def test_preserves_every_non_supplier_field_when_stripping(self) -> None:
    base = with_supplier(name="Testbrand AB")
    data = {**base, "documentKind": "other", "totals": {**base["totals"], "total": 2500}, "prominentAmounts": [{"amount": 2500, "label": "Engångspris"}]}
    result = strip_own_company_as_supplier(data, OWN)
    assert result["documentKind"] == "other"
    assert result["totals"]["total"] == 2500
    assert result["prominentAmounts"] == [{"amount": 2500, "label": "Engångspris"}]
    # A bank agreement that prints the customer is no sales invoice: nothing says "own invoice".
    assert "sellerIsOwnCompany" not in result

  @pytest.mark.parametrize("document_kind", ["supplier_invoice", "credit_note"])
  def test_reads_an_invoice_or_a_credit_note_the_company_itself_issued_as_its_own(self, document_kind: str) -> None:
    base = with_supplier(name="Testbrand AB", vatNumber="SE556677889901")
    result = strip_own_company_as_supplier({**base, "documentKind": document_kind, "totals": {**base["totals"], "total": 1250}}, OWN)
    assert result["supplier"] == STRIPPED_SUPPLIER
    assert result["documentKind"] == "other"
    assert result["sellerIsOwnCompany"] is True
    assert result["totals"]["total"] == 1250

  @pytest.mark.parametrize("document_kind", ["receipt", "government_letter", None])
  def test_leaves_a_receipt_a_letter_and_an_unclassified_reading_as_they_were_read(self, document_kind: str | None) -> None:
    result = strip_own_company_as_supplier({**with_supplier(name="Testbrand AB"), "documentKind": document_kind}, OWN)
    assert result["supplier"] == STRIPPED_SUPPLIER
    assert result["documentKind"] == document_kind
    assert "sellerIsOwnCompany" not in result

  def test_never_marks_another_sellers_invoice_as_the_companys_own(self) -> None:
    data = {**with_supplier(name="Något AB", orgNumber="5591234567"), "documentKind": "supplier_invoice"}
    assert strip_own_company_as_supplier(data, OWN) is data

  @pytest.mark.asyncio
  async def test_fetch_own_company_identity_degrades_to_nulls_on_a_reported_query_error(self, session: AsyncSession) -> None:
    # The query error the TS mocked is a real one: "company-1" is no uuid, so the lookup's cast fails.
    assert await fetch_own_company_identity(session, "company-1") == {"orgNumber": None, "name": None, "companyId": "company-1"}


class TestDropMalformedVatNumber:
  """crm#1411."""

  def test_clears_a_vat_code_label_and_keeps_the_rest_of_the_supplier(self) -> None:
    seller = {"name": "Synthetic Hosting Inc.", "address": "101 Townsend St, San Francisco, CA 94107"}
    result = drop_malformed_vat_number(with_supplier(**seller, vatNumber="SESL000D"))
    assert result["supplier"] == {**STRIPPED_SUPPLIER, **seller}

  @pytest.mark.parametrize("vat_number", ["SE556677889901", "IE3668997OH", "GB123456789", None])
  def test_leaves_a_real_vat_number_a_non_eu_one_and_none_alone(self, vat_number: str | None) -> None:
    data = with_supplier(vatNumber=vat_number)
    assert drop_malformed_vat_number(data) is data


class TestAgentExtractionSchema:
  """Python-only: AgentExtractionSchema (the MCP server's agent-supplied reading) has no TS test of its own."""

  def test_keeps_a_cost_account_suggestion_and_moves_line_items_last(self) -> None:
    parsed = parse_agent_extraction_schema({**VALID_RESULT, "lineItems": [{**VALID_RESULT["lineItems"][0], "accountSuggestion": "5410"}]})
    assert parsed["lineItems"][0]["accountSuggestion"] == "5410"
    assert list(parsed)[-1] == "lineItems"

  def test_refuses_an_account_outside_classes_4_to_7_and_a_non_string(self) -> None:
    for bad, code in (("1930", "invalid_format"), ("54100", "invalid_format"), (5410, "invalid_type")):
      with pytest.raises(ZodValidationError) as refused:
        parse_agent_extraction_schema({**VALID_RESULT, "lineItems": [{**VALID_RESULT["lineItems"][0], "accountSuggestion": bad}]})
      assert [(i.code, i.path) for i in refused.value.issues] == [(code, ["lineItems", 0, "accountSuggestion"])]

  def test_the_ai_schema_still_forces_the_suggestion_to_null(self) -> None:
    parsed = parse_extraction_schema({**VALID_RESULT, "lineItems": [{**VALID_RESULT["lineItems"][0], "accountSuggestion": "5410"}]})
    assert parsed["lineItems"][0]["accountSuggestion"] is None


class TestJsRegexSemantics:
  """Python-only: Zod's .regex() runs JS regexes without the u flag, so `\\d` is ASCII 0-9 only."""

  def test_non_ascii_digits_degrade_purchase_time_and_card_last4_to_null(self) -> None:
    parsed = parse_extraction_schema({**VALID_RESULT, "purchaseTime": "1\u0663:30", "payment": {"method": "card", "cardLast4": "\u0661\u0662\u0663\u0664"}})
    assert parsed["purchaseTime"] is None
    assert parsed["payment"] == {"method": "card", "cardLast4": None}

  def test_a_trailing_newline_does_not_pass_the_anchored_patterns(self) -> None:
    parsed = parse_extraction_schema({**VALID_RESULT, "purchaseTime": "13:30\n", "payment": {"method": "card", "cardLast4": "123\n"}})
    assert parsed["purchaseTime"] is None
    assert parsed["payment"] == {"method": "card", "cardLast4": None}
