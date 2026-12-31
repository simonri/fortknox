"""Port of src/lib/arkiv/documents/__tests__/title.test.ts: what a document is called and when it is from."""

from typing import Any

import pytest
from api.arkiv.documents.title import document_date, document_title, file_stem, underlag_payload


def _payload(**fields: str | float) -> dict[str, Any]:
  return {
    k: {"value": v, "normalized": v, "page": 1, "quote": None, "bbox": None, "confidence": 1, "method": "consensus", "readings": []} for k, v in fields.items()
  }


class TestDocumentTitle:
  @pytest.mark.parametrize(
    ("doc_type", "file_name", "payload", "title"),
    [
      ("supplier_invoice", "IMG_7485.jpg", _payload(supplier_name="Rollup-Kungen", invoice_number="215066768"), "Faktura Rollup-Kungen 215066768"),
      ("receipt", "IMG_7481.jpg", _payload(merchant_name="Balzac"), "Kvitto Balzac"),
      ("decision.skatteverket", "IMG_7483.jpg", _payload(decision_type="registerutdrag"), "Registerutdrag från Skatteverket"),
      (
        "registration.bolagsverket",
        "Registreringsbevis_559538-6219.pdf",
        _payload(company_name="Arcim Technology AB"),
        "Registreringsbevis Arcim Technology AB",
      ),
      ("filing.bolagsverket", "Anmälan.pdf", _payload(filing_type="ändringsanmälan (ny styrelseledamot)"), "Ändringsanmälan till Bolagsverket"),
      ("minutes.agm", "x.pdf", _payload(meeting_kind="extra", meeting_date="2026-05-22"), "Extra bolagsstämma 2026-05-22"),
      ("annual_report", "ar.pdf", _payload(fiscal_year_end="2025-12-31"), "Årsredovisning 2025"),
    ],
  )
  def test_names_a_photo_by_what_it_is_rather_than_by_its_file(self, doc_type: str, file_name: str, payload: dict[str, Any], title: str) -> None:
    assert document_title(doc_type=doc_type, file_name=file_name, payload=payload) == title

  def test_prefers_the_agreement_title_falls_back_to_the_kind_and_then_to_the_file_name(self) -> None:
    almi = _payload(lender_name="Almi")
    assert document_title(doc_type="agreement.loan", file_name="500050956.pdf", payload=almi, agreement_title="Lån 500050956") == "Lån 500050956"
    stockholm = _payload(lender_name="Almi Stockholm AB")
    assert document_title(doc_type="agreement.loan", file_name="500050956.pdf", payload=stockholm) == "Låneavtal Almi Stockholm AB"
    assert document_title(doc_type="agreement.shareholder", file_name="sha.pdf", payload={}) == "Aktieägaravtal"
    assert document_title(doc_type="receipt", file_name="IMG_7480.jpg", payload={}) == "IMG_7480"
    assert document_title(doc_type=None, file_name="scan.pdf", payload=None) == "scan"
    assert file_stem("Avtal.final.PDF") == "Avtal.final"


class TestDocumentDate:
  def test_reads_the_date_the_document_carries_by_type_and_nothing_else(self) -> None:
    assert document_date("supplier_invoice", _payload(invoice_date="2026-04-10", due_date="2026-04-24")) == "2026-04-10"
    assert document_date("minutes.board", _payload(meeting_date="2026-05-22")) == "2026-05-22"
    assert document_date("agreement.loan", _payload(signed_on="2025-01-15", disbursed_on="2026-02-02")) == "2025-01-15"
    assert document_date("registration.bolagsverket", _payload(registration_date="2025-07-17", issued_on="2026-07-28")) == "2026-07-28"
    assert document_date("receipt", _payload(receipt_date="igår")) is None
    assert document_date("other", None) is None


class TestUnderlagPayload:
  READ: dict[str, Any] = {
    "supplier": {"name": " Systembolaget "},
    "invoice": {"invoiceNumber": "4990", "invoiceDate": "2026-09-11", "currency": "SEK"},
    "totals": {"total": 2388.8},
  }

  def test_carries_the_inbox_reading_into_the_payload_for_a_receipt(self) -> None:
    p = underlag_payload(self.READ, "receipt")
    assert {name: stored["normalized"] for name, stored in p.items()} == {
      "merchant_name": "Systembolaget",
      "supplier_name": "Systembolaget",
      "invoice_number": "4990",
      "receipt_date": "2026-09-11",
      "invoice_date": "2026-09-11",
      "total_amount": 2388.8,
      "currency": "SEK",
    }
    assert document_title(doc_type="receipt", file_name="IMG_7483.jpg", payload=p) == "Kvitto Systembolaget"

  def test_lends_only_the_counterparty_and_the_date_to_a_document_that_is_not_a_receipt_or_an_invoice(self) -> None:
    minutes = underlag_payload(self.READ, "minutes.agm")
    assert minutes["supplier_name"]["normalized"] == "Systembolaget"
    assert not {"total_amount", "currency", "invoice_number"} & minutes.keys()
    assert underlag_payload(self.READ, None)["total_amount"]["normalized"] == 2388.8
    assert underlag_payload(None, "receipt") == {}
    assert underlag_payload({"supplier": {"name": "   "}}, "receipt") == {}
