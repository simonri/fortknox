"""Port of src/lib/documents/reading/__tests__/resolve.test.ts: the one reading of a document, field by field."""

import copy
from typing import Any

import pytest
from api.documents.reading.assemble import ArkivRecord
from api.documents.reading.resolve import ReadingInputs, ReadingItemRow, resolve_document_reading
from api.documents.reading.types import READING_FIELD_NAMES, READING_TERMS
from api.invoices.peppol_inbound_ubl import parse_ubl_json_document
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction
from api.tests.documents.reading_fixtures import (
  SELLER_ORG,
  SELLER_VAT,
  credit_note_extraction,
  fake_seller_country,
  peppol_credit_note_json,
  peppol_invoice_json,
  receipt_extraction,
)

ITEM_ID = "11111111-1111-4111-8111-111111111111"
DOC_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
MODEL = "claude-sonnet-4-6"
READ_AT = "2026-10-02T10:00:00.000Z"


@pytest.fixture(autouse=True)
def _seller_country(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_seller_country(monkeypatch)


def matches(actual: Any, expected: Any) -> bool:
  """vitest's toMatchObject: every key expected is there and matches, arrays element by element at the same length."""
  if isinstance(expected, dict):
    return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
  if isinstance(expected, list):
    return isinstance(actual, list) and len(actual) == len(expected) and all(matches(a, e) for a, e in zip(actual, expected, strict=True))
  return actual == expected


def clone(value: Any) -> Any:
  return copy.deepcopy(value)


def item(**overrides: Any) -> ReadingItemRow:
  return {
    "id": ITEM_ID,
    "document_id": DOC_ID,
    "source": "upload",
    "extracted_data": None,
    "extraction_skipped": False,
    "kind_hint": None,
    "channel_context": None,
    "email_from": None,
    "email_received_at": None,
    "matched_supplier_id": None,
    **overrides,  # type: ignore[typeddict-item]
  }


def doc(**overrides: Any) -> dict[str, Any]:
  return {
    "id": DOC_ID,
    "mime_type": "image/jpeg",
    "file_name": "kvitto.jpg",
    "upload_source": "file_upload",
    "doc_type": None,
    "extracted_data": None,
    "extraction_model": None,
    "extracted_at": None,
    "model_reading": None,
    **overrides,
  }


def inputs(**overrides: Any) -> ReadingInputs:
  return {
    "item": None,
    "document": None,
    "peppol": None,
    "peppol_to_extraction": peppol_document_to_extraction,
    "arkiv": None,
    "supplier": None,
    **overrides,  # type: ignore[typeddict-item]
  }


def peppol_item(json: dict[str, Any], extracted: dict[str, Any] | None = None) -> dict[str, Any]:
  parsed = parse_ubl_json_document(json)
  assert parsed is not None
  stored = extracted if extracted is not None else clone(peppol_document_to_extraction(parsed))
  return {
    "parsed": parsed,
    "stored": stored,
    "item": item(
      source="peppol",
      extracted_data=stored,
      email_from="Exempel Leverantör AB",
      email_received_at="2026-10-01T08:00:00.000Z",
      channel_context={
        "channel": "peppol",
        "peppol_provider": "qvalia",
        "peppol_document_id": "pd-1",
        "peppol_document_type": parsed.document_type,
        "peppol_sender_endpoint": f"0007:{SELLER_ORG}",
        "peppol_xml_document_id": "xml-doc",
      },
    ),
    "document": doc(mime_type="application/pdf", file_name="faktura.pdf", upload_source="e_invoice", extraction_model=None),
  }


class TestTheEn16931Vocabulary:
  def test_names_a_business_term_for_every_field(self) -> None:
    import re

    for field in READING_FIELD_NAMES:
      assert re.fullmatch(r"B[TG]-\d+", READING_TERMS[field]["term"])
    assert READING_TERMS["seller_legal_registration_identifier"]["term"] == "BT-30"
    assert READING_TERMS["amount_due_for_payment"]["term"] == "BT-115"
    assert READING_TERMS["preceding_invoice_reference"]["term"] == "BT-25"


class TestAPeppolInvoice:
  def test_reads_every_field_from_the_ubl_as_exakt_lines_included(self) -> None:
    p = peppol_item(peppol_invoice_json())
    reading = resolve_document_reading(inputs(item=p["item"], document=p["document"], peppol=p["parsed"]))
    assert reading["notes"] == []
    for field in reading["fields"].values():
      assert matches(field, {"source": "xml", "evidence": "exakt"})
    assert matches(
      reading["fields"],
      {
        "seller_name": {"value": "Exempel Leverantör AB"},
        "seller_legal_registration_identifier": {"value": SELLER_ORG},
        "seller_vat_identifier": {"value": SELLER_VAT},
        "seller_country_code": {"value": "SE"},
        "document_type": {"value": "supplier_invoice"},
        "invoice_type_code": {"value": "380"},
        "invoice_number": {"value": "INV-1001"},
        "invoice_issue_date": {"value": "2026-10-01"},
        "payment_due_date": {"value": "2026-10-31"},
        "invoice_currency_code": {"value": "SEK"},
        "amount_due_for_payment": {"value": 1250},
        "vat_breakdown": {"value": [{"vat_category_rate": 25, "vat_category_taxable_amount": 1000, "vat_category_tax_amount": 250, "vat_category_code": "S"}]},
        "remittance_information": {"value": "1234567897"},
        "payment_account_bankgiro": {"value": "123-4567"},
        "invoice_lines": {
          "value": [
            {
              "invoice_line_identifier": "1",
              "item_name": "Konsulttimme",
              "invoiced_quantity": 2,
              "item_net_price": 500,
              "invoice_line_net_amount": 1000,
              "invoiced_item_vat_category_code": "S",
              "invoiced_item_vat_rate": 25,
            }
          ]
        },
      },
    )
    assert "preceding_invoice_reference" not in reading["fields"]
    assert reading["door"] == {"intake_source": "peppol", "sender": f"0007:{SELLER_ORG}", "received_at": "2026-10-01T08:00:00.000Z"}
    assert next(iter(reading["fields"])) == "seller_name"

  def test_a_persons_correction_outranks_the_xml_every_other_field_stays_exakt(self) -> None:
    p = peppol_item(peppol_invoice_json())
    stored = p["stored"]
    stored["invoice"]["dueDate"] = "2026-11-15"
    stored["invoice"]["paymentReference"] = None
    row = peppol_item(peppol_invoice_json(), stored)["item"]
    reading = resolve_document_reading(inputs(item=row, document=p["document"], peppol=p["parsed"]))
    assert reading["fields"]["payment_due_date"] == {"value": "2026-11-15", "source": "person", "evidence": "ditt_val"}
    assert reading["fields"]["remittance_information"] == {"value": None, "source": "person", "evidence": "ditt_val"}
    assert reading["fields"]["invoice_issue_date"] == {"value": "2026-10-01", "source": "xml", "evidence": "exakt"}

  def test_is_no_correction_when_the_stored_reading_predates_a_field_the_mapping_now_reads(self) -> None:
    p = peppol_item(peppol_invoice_json())
    stored = p["stored"]
    stored["supplier"]["bankgiro"] = "1234567"
    del stored["supplier"]["iban"]
    del stored["supplier"]["bic"]
    row = peppol_item(peppol_invoice_json(), stored)["item"]
    reading = resolve_document_reading(inputs(item=row, document=p["document"], peppol=p["parsed"]))
    # Hyphenless, the same giro: not a correction either.
    assert matches(reading["fields"]["payment_account_bankgiro"], {"value": "123-4567", "source": "xml"})
    assert all(f["source"] == "xml" for f in reading["fields"].values())

  def test_falls_back_to_the_item_reading_unverified_when_the_ubl_cannot_be_found(self) -> None:
    p = peppol_item(peppol_invoice_json())
    del p["stored"]["supplier"]["orgNumber"]
    reading = resolve_document_reading(inputs(item=p["item"], document=p["document"], peppol=None))
    assert reading["notes"] == ["structured_source_missing", "origin_unknown"]
    assert matches(reading["fields"]["invoice_number"], {"source": "vision", "evidence": "trolig"})
    assert "invoice_lines" not in reading["fields"]
    # Nothing read the organisationsnummer, so the door's sender endpoint stands in.
    assert matches(reading["fields"]["seller_legal_registration_identifier"], {"value": SELLER_ORG, "source": "door"})


class TestAPeppolCreditNote:
  def test_names_the_credited_invoice_and_books_its_amounts_below_zero(self) -> None:
    p = peppol_item(peppol_credit_note_json())
    reading = resolve_document_reading(inputs(item=p["item"], document=p["document"], peppol=p["parsed"]))
    assert matches(
      reading["fields"],
      {
        "document_type": {"value": "credit_note", "source": "xml", "evidence": "exakt"},
        "invoice_type_code": {"value": "381", "source": "xml"},
        "invoice_number": {"value": "CN-77"},
        "preceding_invoice_reference": {"value": "INV-1001", "source": "xml", "evidence": "exakt"},
        "amount_due_for_payment": {"value": -1250},
        "vat_breakdown": {
          "value": [{"vat_category_rate": 25, "vat_category_taxable_amount": -1000, "vat_category_tax_amount": -250, "vat_category_code": "S"}]
        },
      },
    )
    assert matches(reading["fields"]["invoice_lines"]["value"][0], {"invoice_line_net_amount": -1000, "item_net_price": -500})


class TestAReceiptReadByVision:
  extraction = receipt_extraction()
  document = doc(extracted_data=receipt_extraction(), extraction_model=MODEL, extracted_at=READ_AT)

  def test_is_the_model_reading_trolig_unless_something_agrees_and_carries_no_lines(self) -> None:
    reading = resolve_document_reading(inputs(item=item(extracted_data=clone(self.extraction)), document=self.document))
    fields = reading["fields"]
    assert reading["notes"] == []
    assert fields["seller_name"] == {"value": "Kafé Exempel", "source": "vision", "evidence": "trolig"}
    assert fields["document_type"] == {"value": "receipt", "source": "vision", "evidence": "trolig"}
    assert "invoice_lines" not in fields
    assert "seller_country_code" not in fields
    # The two VAT rows add up to the total: that corroborates both.
    assert fields["amount_due_for_payment"] == {"value": 148, "source": "vision", "evidence": "stark", "corroborated_by": ["vat_breakdown"]}
    assert matches(fields["vat_breakdown"], {"evidence": "stark", "corroborated_by": ["vat_breakdown"]})
    assert reading["door"] == {"intake_source": "upload", "sender": None, "received_at": None}

  def test_is_stark_with_page_and_quote_where_the_arkiv_record_read_the_same_and_trolig_where_it_did_not(self) -> None:
    arkiv: ArkivRecord = {
      "schema_type": "receipt",
      "payload": {
        "merchant_name": {"value": "KAFÉ EXEMPEL", "normalized": "KAFÉ EXEMPEL", "page": 1, "quote": "KAFÉ EXEMPEL"},
        "receipt_date": {"value": "2 oktober 2026", "normalized": "2026-10-02", "page": 1, "quote": "2 okt 2026 10:14"},
        "receipt_number": {"value": "K-43", "normalized": "K-43", "page": 1, "quote": "Kvitto K-43"},
      },
    }
    reading = resolve_document_reading(inputs(item=item(extracted_data=clone(self.extraction)), document=self.document, arkiv=arkiv))
    assert reading["fields"]["seller_name"] == {
      "value": "Kafé Exempel",
      "source": "vision",
      "evidence": "stark",
      "page": 1,
      "quote": "KAFÉ EXEMPEL",
      "corroborated_by": ["second_reading"],
    }
    assert matches(reading["fields"]["invoice_issue_date"], {"evidence": "stark", "page": 1, "quote": "2 okt 2026 10:14"})
    assert reading["fields"]["invoice_number"] == {"value": "K-42", "source": "vision", "evidence": "trolig"}

  def test_never_makes_a_total_promoted_from_a_prominent_amount_stark(self) -> None:
    promoted = receipt_extraction(totalSource="prominent")
    reading = resolve_document_reading(
      inputs(item=item(extracted_data=clone(promoted)), document=doc(extracted_data=promoted, extraction_model=MODEL, extracted_at=READ_AT))
    )
    assert reading["fields"]["amount_due_for_payment"] == {"value": 148, "source": "vision", "evidence": "trolig"}

  def test_a_mail_body_is_read_as_text(self) -> None:
    reading = resolve_document_reading(
      inputs(
        item=item(source="email", extracted_data=clone(self.extraction), email_from="kvitto@example.test"),
        document={**self.document, "mime_type": "text/html"},
      )
    )
    assert reading["fields"]["seller_name"]["source"] == "text"
    assert matches(reading["door"], {"intake_source": "intake_email", "sender": "kvitto@example.test"})


def _corrected() -> tuple[dict[str, Any], dict[str, Any]]:
  model = receipt_extraction()
  corrected = clone(model)
  corrected["supplier"]["name"] = "Kafé Exempel Södermalm"
  corrected["invoice"]["invoiceDate"] = "2026-10-03"
  corrected["invoice"]["invoiceNumber"] = None
  corrected["documentKind"] = "supplier_invoice"
  return model, corrected


class TestACorrectedReading:
  def test_marks_what_the_person_changed_as_ditt_val_against_the_kept_model_reading_the_rest_as_the_models(self) -> None:
    model, corrected = _corrected()
    # The mirror wrote the correction onto the document and kept the model's reading.
    document = doc(
      extracted_data=corrected,
      extraction_model=MODEL,
      extracted_at=READ_AT,
      model_reading={"extracted_data": model, "extraction_model": MODEL, "extracted_at": READ_AT},
    )
    fields = resolve_document_reading(inputs(item=item(extracted_data=corrected), document=document))["fields"]
    assert fields["seller_name"] == {"value": "Kafé Exempel Södermalm", "source": "person", "evidence": "ditt_val"}
    assert fields["invoice_issue_date"] == {"value": "2026-10-03", "source": "person", "evidence": "ditt_val"}
    assert fields["invoice_number"] == {"value": None, "source": "person", "evidence": "ditt_val"}
    assert fields["document_type"] == {"value": "supplier_invoice", "source": "person", "evidence": "ditt_val"}
    assert matches(fields["seller_legal_registration_identifier"], {"source": "vision"})
    assert matches(fields["amount_due_for_payment"], {"source": "vision", "evidence": "stark"})

  def test_reads_the_same_from_a_correction_made_before_the_mirror_existed_only_the_item_holds_it(self) -> None:
    model, corrected = _corrected()
    document = doc(extracted_data=model, extraction_model=MODEL, extracted_at=READ_AT)
    fields = resolve_document_reading(inputs(item=item(extracted_data=corrected), document=document))["fields"]
    assert fields["seller_name"]["source"] == "person"
    assert "payment_due_date" not in fields

  def test_a_persons_value_the_arkiv_record_also_read_keeps_its_page_and_quote(self) -> None:
    model, corrected = _corrected()
    document = doc(extracted_data=model, extraction_model=MODEL, extracted_at=READ_AT)
    arkiv: ArkivRecord = {"schema_type": "receipt", "payload": {"receipt_date": {"normalized": "2026-10-03", "page": 2, "quote": "3/10 2026"}}}
    fields = resolve_document_reading(inputs(item=item(extracted_data=corrected), document=document, arkiv=arkiv))["fields"]
    assert fields["invoice_issue_date"] == {"value": "2026-10-03", "source": "person", "evidence": "ditt_val", "page": 2, "quote": "3/10 2026"}

  def test_a_marked_correction_stays_ditt_val_after_a_new_reading_that_agrees_with_it_and_on_an_agent_reading(self) -> None:
    _model, corrected = _corrected()
    # "Tolka om" read the person's values too; personFields says who decided them.
    reread = clone(corrected)
    reread["personFields"] = ["supplier.name", "invoice.invoiceDate"]
    document = doc(extracted_data=corrected, extraction_model=MODEL, extracted_at=READ_AT)
    fields = resolve_document_reading(inputs(item=item(extracted_data=reread), document=document))["fields"]
    assert fields["seller_name"] == {"value": "Kafé Exempel Södermalm", "source": "person", "evidence": "ditt_val"}
    assert matches(fields["invoice_issue_date"], {"source": "person", "evidence": "ditt_val"})
    assert matches(fields["seller_legal_registration_identifier"], {"source": "vision"})

    agent = {**reread, "confidence": 0.95}
    by_agent = resolve_document_reading(inputs(item=item(extracted_data=agent), document=document))
    assert by_agent["notes"] == ["agent_reading"]
    assert matches(by_agent["fields"]["seller_name"], {"source": "person", "evidence": "ditt_val"})
    assert matches(by_agent["fields"]["amount_due_for_payment"], {"source": "vision"})

  def test_a_declared_receipt_still_outranks_a_person_who_called_it_an_invoice_by_the_inbox_kind_rule(self) -> None:
    model, corrected = _corrected()
    document = doc(extracted_data=model, extraction_model=MODEL, extracted_at=READ_AT)
    reading = resolve_document_reading(inputs(item=item(extracted_data=corrected, kind_hint="receipt"), document=document))
    # The model read a receipt too: the declared kind is corroborated.
    assert reading["fields"]["document_type"] == {"value": "receipt", "source": "door", "evidence": "stark", "corroborated_by": ["declared_kind"]}


class TestACreditNoteReadByTheModel:
  def test_names_the_credited_invoice_as_read_and_the_arkiv_record_corroborates_the_positive_printed_amount(self) -> None:
    extraction = credit_note_extraction()
    document = doc(mime_type="application/pdf", extracted_data=extraction, extraction_model=MODEL, extracted_at=READ_AT, doc_type="credit_note")
    arkiv: ArkivRecord = {
      "schema_type": "credit_note",
      "payload": {
        "total_amount": {"value": "500,00 kr", "normalized": 500, "page": 1, "quote": "Att få tillbaka 500,00 kr"},
        "invoice_reference": {"value": "INV-0900", "normalized": "INV-0900", "page": 1, "quote": "Avser faktura INV-0900"},
      },
    }
    fields = resolve_document_reading(inputs(item=item(extracted_data=clone(extraction)), document=document, arkiv=arkiv))["fields"]
    assert fields["document_type"] == {"value": "credit_note", "source": "vision", "evidence": "stark", "corroborated_by": ["second_reading"]}
    assert matches(fields["preceding_invoice_reference"], {"value": "INV-0900", "evidence": "stark", "quote": "Avser faktura INV-0900"})
    assert matches(fields["amount_due_for_payment"], {"value": -500, "evidence": "stark", "page": 1, "corroborated_by": ["second_reading", "vat_breakdown"]})
    # The VAT number embeds the organisationsnummer: they corroborate each other.
    assert matches(fields["seller_vat_identifier"], {"evidence": "stark", "corroborated_by": ["vat_identifier"]})
    assert matches(fields["seller_country_code"], {"value": "SE", "source": "vision"})

  def test_the_matched_suppliers_card_corroborates_the_seller_and_the_bankgiro(self) -> None:
    extraction = credit_note_extraction()
    document = doc(mime_type="application/pdf", extracted_data=extraction, extraction_model=MODEL, extracted_at=READ_AT)
    supplier = {"name": "Exempel Leverantör AB", "org_number": "550000-0001", "vat_number": None, "bankgiro": "1234567", "plusgiro": None, "iban": None}
    fields = resolve_document_reading(inputs(item=item(extracted_data=clone(extraction), matched_supplier_id="s-1"), document=document, supplier=supplier))[
      "fields"
    ]
    assert matches(fields["seller_name"], {"evidence": "stark", "corroborated_by": ["supplier_register"]})
    assert fields["seller_legal_registration_identifier"]["corroborated_by"] == ["supplier_register", "vat_identifier"]
    assert matches(fields["payment_account_bankgiro"], {"value": "123-4567", "evidence": "stark", "corroborated_by": ["supplier_register"]})


class TestOriginsACorrectionCannotBeMeasuredAgainst:
  def test_attributes_everything_to_the_model_when_the_document_keeps_no_model_reading(self) -> None:
    reading = resolve_document_reading(inputs(item=item(extracted_data=clone(receipt_extraction())), document=doc()))
    assert reading["notes"] == ["origin_unknown"]
    assert matches(reading["fields"]["seller_name"], {"source": "vision", "evidence": "trolig"})

  def test_an_item_the_model_never_read_holds_only_a_persons_values_not_the_skeletons_default_currency(self) -> None:
    typed = {
      "supplier": {"name": "Hantverkare AB", "orgNumber": None},
      "invoice": {"invoiceNumber": None, "invoiceDate": "2026-10-04", "currency": "SEK"},
      "totals": {"total": 1999},
      "lineItems": [],
      "vatBreakdown": [],
      "confidence": 0,
    }
    reading = resolve_document_reading(
      inputs(item=item(extracted_data=typed, extraction_skipped=True), document=doc(extraction_model="skipped:ai_unconfigured"))
    )
    assert reading["notes"] == []
    assert reading["fields"] == {
      "seller_name": {"value": "Hantverkare AB", "source": "person", "evidence": "ditt_val"},
      "invoice_issue_date": {"value": "2026-10-04", "source": "person", "evidence": "ditt_val"},
      "amount_due_for_payment": {"value": 1999, "source": "person", "evidence": "ditt_val"},
    }

  def test_an_item_the_model_never_read_takes_its_kind_from_what_a_person_typed_negative_amounts_read_as_a_credit(self) -> None:
    typed = {
      "supplier": {"name": "Hantverkare AB"},
      "invoice": {"currency": "SEK"},
      "totals": {"subtotal": -800, "vatAmount": -200, "total": -1000},
      "confidence": 0,
    }
    reading = resolve_document_reading(
      inputs(item=item(extracted_data=typed, extraction_skipped=True), document=doc(extraction_model="skipped:ai_unconfigured"))
    )
    assert reading["fields"]["document_type"] == {"value": "credit_note", "source": "person", "evidence": "ditt_val"}

  def test_an_agents_reading_is_a_machine_reading_never_ditt_val(self) -> None:
    agent = {**receipt_extraction(), "confidence": 0.95}
    document = doc(
      extracted_data=agent,
      extraction_model=MODEL,
      extracted_at=READ_AT,
      model_reading={
        "extracted_data": receipt_extraction(totals={"subtotal": None, "vatAmount": None, "total": 150}),
        "extraction_model": MODEL,
        "extracted_at": READ_AT,
      },
    )
    reading = resolve_document_reading(inputs(item=item(extracted_data=agent), document=document))
    assert reading["notes"] == ["agent_reading"]
    assert not any(f["source"] == "person" for f in reading["fields"].values())
    assert reading["fields"]["amount_due_for_payment"]["value"] == 148


class TestTheDeclaredKind:
  def test_a_lev_tag_decides_the_kind_stark_when_the_model_read_the_same(self) -> None:
    extraction = receipt_extraction(documentKind="supplier_invoice")
    document = doc(extracted_data=extraction, extraction_model=MODEL, extracted_at=READ_AT)
    reading = resolve_document_reading(inputs(item=item(extracted_data=clone(extraction), kind_hint="supplier_invoice"), document=document))
    assert reading["fields"]["document_type"] == {"value": "supplier_invoice", "source": "door", "evidence": "stark", "corroborated_by": ["declared_kind"]}


class TestADocumentWithoutAnInboxItem:
  def test_reads_the_document_row_alone_and_names_its_door(self) -> None:
    extraction = receipt_extraction()
    reading = resolve_document_reading(inputs(document=doc(extracted_data=extraction, extraction_model=MODEL, extracted_at=READ_AT, upload_source="whatsapp")))
    assert reading["inbox_item_id"] is None
    assert reading["document_id"] == DOC_ID
    assert reading["door"]["intake_source"] == "whatsapp"
    assert reading["fields"]["seller_name"]["source"] == "vision"

  def test_is_empty_not_a_failure_when_nothing_was_read(self) -> None:
    reading = resolve_document_reading(inputs())
    assert reading == {
      "document_id": None,
      "inbox_item_id": None,
      "fields": {},
      "door": {"intake_source": None, "sender": None, "received_at": None},
      "notes": [],
    }
