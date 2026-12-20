"""reading/schema.ts has no test of its own; this holds the schema to what resolve.py answers, so the contract the v1
OpenAPI document shows describes a real reading."""

import pytest
from api.documents.reading.resolve import resolve_document_reading
from api.documents.reading.schema import DocumentReadingSchema
from api.documents.reading.types import READING_FIELD_NAMES
from api.invoices.peppol_inbox_delivery import peppol_document_to_extraction
from api.tests.documents.reading_fixtures import fake_seller_country, peppol_invoice_json
from api.tests.documents.test_reading_resolve import inputs, peppol_item


@pytest.fixture(autouse=True)
def _seller_country(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_seller_country(monkeypatch)


class TestDocumentReadingSchema:
  def test_names_every_reading_field_and_describes_a_full_peppol_reading(self) -> None:
    properties = DocumentReadingSchema.model_json_schema()["$defs"]["DocumentReadingFields"]["properties"]
    assert list(properties) == list(READING_FIELD_NAMES)
    p = peppol_item(peppol_invoice_json())
    reading = resolve_document_reading(inputs(item=p["item"], document=p["document"], peppol=p["parsed"], peppol_to_extraction=peppol_document_to_extraction))
    parsed = DocumentReadingSchema.model_validate(reading)
    assert parsed.fields.invoice_lines is not None
    assert parsed.fields.invoice_lines.value[0].invoice_line_identifier == "1"  # type: ignore[index]

  def test_refuses_an_evidence_level_outside_the_vocabulary(self) -> None:
    with pytest.raises(ValueError):
      DocumentReadingSchema.model_validate(
        {
          "document_id": None,
          "inbox_item_id": None,
          "fields": {"seller_name": {"value": "x", "source": "xml", "evidence": "certain"}},
          "door": {"intake_source": None, "sender": None, "received_at": None},
          "notes": [],
        }
      )
