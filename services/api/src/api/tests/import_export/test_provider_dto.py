"""Port of src/lib/providers/__tests__/document-number.test.ts, the invoice number rule the Bokio, Briox and WINT sales
mappers share, and provider_dto.nested, the one reading of an object a provider payload nests under a key."""

from typing import Any

import pytest
from api.migration_providers.provider_dto import InvoiceStatusCode, nested, sales_document_number, stated_document_number


def test_reads_the_nested_object() -> None:
  assert nested({"ref": {"id": "x"}}, "ref") == {"id": "x"}


@pytest.mark.parametrize("raw", [{}, *({"ref": value} for value in (None, "", "abc", 0, 5, True, [], [{"id": "x"}]))])
def test_is_empty_for_anything_else(raw: dict[str, Any]) -> None:
  assert nested(raw, "ref") == {}


class TestStatedDocumentNumber:
  def test_trims_and_stringifies_a_stated_number(self) -> None:
    assert [stated_document_number(value) for value in (" F-77 ", 4711)] == ["F-77", "4711"]

  def test_reads_null_and_blank_as_no_number(self) -> None:
    assert [stated_document_number(value) for value in (None, "   ")] == ["", ""]


class TestSalesDocumentNumber:
  def test_keeps_a_stated_number_whatever_the_status(self) -> None:
    assert sales_document_number("1001", 7, "draft") == "1001"
    assert sales_document_number(1001, 7, "sent") == "1001"

  def test_gives_a_draft_or_cancelled_document_without_a_number_none_never_the_record_id(self) -> None:
    assert sales_document_number(None, 7, "draft") == ""
    assert sales_document_number("", 7, "cancelled") == ""

  @pytest.mark.parametrize("status", ["sent", "booked", "paid", "overdue", "credited"])
  def test_keeps_the_record_id_on_an_issued_document_which_the_insert_could_not_store_without_one(self, status: InvoiceStatusCode) -> None:
    assert sales_document_number(None, 7, status) == "7"
    assert sales_document_number(None, None, status) == ""
