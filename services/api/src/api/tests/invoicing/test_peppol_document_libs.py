"""Ports of src/lib/invoices/__tests__/display.test.ts (6) and peppol-document.test.ts (3): the display helpers and the
Peppol document's refusal envelopes, ported early by invoicing.api.01 for /invoices/{id}/peppol."""

import json
from typing import Any

import pytest
import structlog
from api.invoices import peppol_document
from api.invoices.display import invoice_display_number, is_text_like_line
from api.invoices.peppol_document import (
  PEPPOL_CUSTOMER_MISSING_MESSAGE_EN,
  PEPPOL_CUSTOMER_MISSING_MESSAGE_SV,
  PeppolRefusal,
  generate_peppol_document_or_response,
)

LOG = structlog.get_logger()


class TestIsTextLikeLine:
  def test_is_true_for_explicit_text_rows_regardless_of_amounts(self) -> None:
    assert is_text_like_line({"line_type": "text", "quantity": 0, "unit_price": 0}) is True
    assert is_text_like_line({"line_type": "text", "quantity": 2, "unit_price": 100}) is True

  def test_is_true_for_product_rows_with_no_amounts(self) -> None:
    assert is_text_like_line({"line_type": "product", "quantity": 0, "unit_price": 0}) is True
    assert is_text_like_line({"quantity": 0, "unit_price": 0}) is True
    assert is_text_like_line({"quantity": None, "unit_price": None}) is True
    assert is_text_like_line({}) is True

  def test_is_false_as_soon_as_the_row_carries_a_quantity_or_a_price(self) -> None:
    assert is_text_like_line({"line_type": "product", "quantity": 1, "unit_price": 0}) is False
    assert is_text_like_line({"line_type": "product", "quantity": 0, "unit_price": 250}) is False
    assert is_text_like_line({"line_type": "product", "quantity": 0, "unit_price": -250}) is False
    assert is_text_like_line({"quantity": 3, "unit_price": 99.5}) is False


class TestInvoiceDisplayNumber:
  def test_shows_a_received_self_billing_invoice_by_the_customer_number_not_as_a_draft(self) -> None:
    assert invoice_display_number({"invoice_number": None, "external_invoice_number": "S2263"}) == "S2263"

  def test_shows_our_own_number_when_there_is_one(self) -> None:
    assert invoice_display_number({"invoice_number": "F-1042", "external_invoice_number": None}) == "F-1042"

  def test_shows_the_draft_label_when_there_is_no_number_at_all(self) -> None:
    assert invoice_display_number({"invoice_number": None, "external_invoice_number": None}) == "(Utkast)"
    assert invoice_display_number({"invoice_number": None}) == "(Utkast)"


ISSUES = [
  {
    "code": "BUYER_ORG_NUMBER_INVALID",
    "field": "customer.org_number",
    "messageSv": "Köparen måste ha ett giltigt svenskt organisationsnummer.",
    "messageEn": "The buyer must have a valid Swedish organization number.",
  },
  {"code": "SELLER_NAME_REQUIRED", "field": "company.name", "messageSv": "Säljaren måste ha ett namn.", "messageEn": "The seller must have a name."},
]


def envelope(refusal: PeppolRefusal) -> dict[str, Any]:
  return json.loads(bytes(refusal.response.body))["error"]


class TestGeneratePeppolDocumentOrResponse:
  def test_answers_a_failed_bis_preflight_with_the_first_issue_in_both_locales_and_the_full_issue_list(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(peppol_document, "generate_peppol_bis_billing_invoice", lambda *a, **_: {"ok": False, "issues": ISSUES})
    result = generate_peppol_document_or_response({"customer": {"name": "Test AB"}, "items": []}, {}, LOG, "req-1")
    assert isinstance(result, PeppolRefusal)
    assert result.code == "VALIDATION_ERROR"
    assert result.issues == ["BUYER_ORG_NUMBER_INVALID", "SELLER_NAME_REQUIRED"]
    assert result.response.status_code == 400
    body = envelope(result)
    assert body["code"] == "VALIDATION_ERROR"
    assert body["message"] == ISSUES[0]["messageSv"]
    assert body["message_en"] == ISSUES[0]["messageEn"]
    assert body["details"]["issues"] == [{"code": i["code"], "field": i["field"], "message_sv": i["messageSv"], "message_en": i["messageEn"]} for i in ISSUES]

  def test_answers_a_missing_customer_with_its_own_bilingual_sentence(self, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(peppol_document, "generate_peppol_bis_billing_invoice", lambda *a, **_: calls.append(a))
    result = generate_peppol_document_or_response({"customer": None, "items": []}, {}, LOG, "req-1")
    assert calls == []
    assert isinstance(result, PeppolRefusal)
    body = envelope(result)
    assert body["message"] == PEPPOL_CUSTOMER_MISSING_MESSAGE_SV
    assert body["message_en"] == PEPPOL_CUSTOMER_MISSING_MESSAGE_EN
    assert body["details"]["field"] == "invoice.customer"

  def test_returns_the_generated_document_when_the_preflight_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
    document = {
      "ok": True,
      "xml": "<Invoice/>",
      "filename": "invoice.xml",
      "sender": {"scheme": "0007", "identifier": "5560000000"},
      "recipient": {"scheme": "0007", "identifier": "5560000001"},
    }
    monkeypatch.setattr(peppol_document, "generate_peppol_bis_billing_invoice", lambda *a, **_: document)
    assert generate_peppol_document_or_response({"customer": {"name": "Test AB"}, "items": []}, {}, LOG, "req-1") == document
