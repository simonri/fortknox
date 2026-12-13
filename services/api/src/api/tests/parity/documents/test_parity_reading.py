"""src/lib/documents/reading/assemble.ts and resolve.ts against the TS (recorded with
docs/port/tools/parity/record_documents_api05.py at the pin): the canonical values of seeded extractions, the prepaid
deduction, the VAT identifier's country, the field comparisons and the one reading of seeded items and documents, value
for value. vat's swedishVatNumberAbroad is faked to the TS's null: the recorder never puts a Swedish VAT number beside
an address abroad."""

from decimal import Decimal
from typing import Any

import pytest
from api.documents.reading.assemble import country_from_vat_identifier, prepaid_deduction, project_extraction, same_value
from api.documents.reading.resolve import resolve_document_reading
from api.tests.parity.conftest import UNDEFINED
from api.vat import service as vat


@pytest.fixture(autouse=True)
def _seller_country(monkeypatch: pytest.MonkeyPatch) -> None:
  import inspect

  if "PortStub(" in inspect.getsource(vat.swedish_vat_number_abroad):
    monkeypatch.setattr(vat, "swedish_vat_number_abroad", lambda _identity: None)


def _defined(args: list[Any]) -> list[Any]:
  """`undefined` arguments are None to the port (`a ?? null`)."""
  return [None if a is UNDEFINED or repr(a) == "UNDEFINED" else a for a in args]


def _as_stored(value: Any) -> Any:
  """The inputs as jsonb hands them over: numbers are floats (the fixture reads them as Decimal)."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: _as_stored(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_as_stored(v) for v in value]
  return value


def _as_wire(value: Any) -> Any:
  """A float the reading kept as stored, in the shortest round-trip digits JSON writes it with (Python's repr is JS's)."""
  if isinstance(value, float):
    return Decimal(repr(value))
  if isinstance(value, dict):
    return {k: _as_wire(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_as_wire(v) for v in value]
  return value


def _resolve_as_wire(inputs: Any) -> Any:
  return _as_wire(resolve_document_reading(inputs))


def test_the_prepaid_deduction_is_the_ts_number(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(prepaid_deduction, parity_fixture("documents/reading_prepaid_deduction.expected.json.gz"))


def test_the_vat_identifiers_country_is_the_ts_country(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(country_from_vat_identifier, parity_fixture("documents/reading_vat_country.expected.json.gz"))


def test_the_canonical_values_of_an_extraction_are_the_ts_values(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(project_extraction, parity_fixture("documents/reading_project_extraction.expected.json.gz"))


def test_two_sources_agree_where_the_ts_says_they_do(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(same_value, parity_fixture("documents/reading_same_value.expected.json.gz"), args=_defined)


def test_the_one_reading_is_the_ts_reading(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_resolve_as_wire, parity_fixture("documents/reading_resolve.expected.json.gz"), args=_as_stored)
