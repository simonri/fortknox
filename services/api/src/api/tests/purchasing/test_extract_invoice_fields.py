"""Port of src/extensions/general/invoice-inbox/__tests__/extract-invoice-fields.test.ts (48 cases), purchasing.api.03.

Accounted mocked the Bedrock SDK and asserted the Anthropic Messages request. The extraction now goes through the
real api.ai service to OpenRouter's chat-completions API, served by tests/platform/ai_fakes.FakeBackend, so each case
asserts the OpenAI-format literal carrying the same content: an image part, a file part, the cached system block, the
max_tokens cap. A stop at max_tokens is `finish_reason: length`; a thrown SDK call is an exception from the transport.
"Missing AWS credentials" is the unconfigured deployment (no OpenRouter key). sharp is Pillow behind
documents.read.image.fit_image_for_model: the cases that installed a working sharp chain replace it; the default
(failing) chain is the real decoder failing on bytes that are not an image.
"""

import base64
import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from api.ai.config import read_ai_config
from api.ai.json import extract_json_object
from api.ai.meter import AiUsageRow, with_metering
from api.ai.service import ChatCompletionsService
from api.common.zod import ZodValidationError
from api.documents.read.image import FittedImage
from api.settings import settings
from api.supplier_invoices import extract_invoice_fields as module
from api.supplier_invoices.extract_invoice_fields import (
  empty_result,
  extract_invoice_fields,
  parse_agent_extraction_schema,
  parse_extraction_schema,
  strip_own_company_as_supplier,
)
from api.supplier_invoices.service import fetch_own_company_identity
from api.tests.platform.ai_fakes import FakeBackend, clean_ai_settings, text_completion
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
  file_name: str = "f.pdf", mime_type: str = "application/pdf", buffer: bytes = b"%PDF", own_company: dict[str, Any] | None = None
) -> dict[str, Any]:
  return await extract_invoice_fields(buffer=buffer, mime_type=mime_type, file_name=file_name, own_company=own_company)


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
    system_content = backend.bodies[0]["messages"][0]["content"]
    system = system_content if isinstance(system_content, str) else "\n".join(block["text"] for block in system_content)
    assert '"invoiceDate": string | null,      // ISO date YYYY-MM-DD: the invoice date, or on a receipt the purchase date printed on it' in system
    assert "- invoiceDate on receipts: the purchase date printed on the receipt" in system
    assert "The field is NOT invoice-only" in system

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

  async def test_does_not_invoke_the_decoder_for_normal_sized_supported_images(self, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    sharp = install_sharp(monkeypatch, b"never")
    backend.queue(answer(VALID_RESULT))
    await extract("photo.jpg", "image/jpeg", b"JPEG")
    assert sharp.calls == []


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

  @pytest.mark.asyncio
  async def test_fetch_own_company_identity_degrades_to_nulls_on_a_reported_query_error(self, session: AsyncSession) -> None:
    # The query error the TS mocked is a real one: "company-1" is no uuid, so the lookup's cast fails.
    assert await fetch_own_company_identity(session, "company-1") == {"orgNumber": None, "name": None, "companyId": "company-1"}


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
