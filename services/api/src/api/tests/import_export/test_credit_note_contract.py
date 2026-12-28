"""Port of src/lib/providers/__tests__/credit-note-contract.test.ts: the credit note contract of the sales and supplier
DTOs, for every provider and both registers.

The importer reads one signal to decide that a document is a kreditfaktura: `invoiceTypeCode` 381. A mapper that leaves it
unset lands the credit note as an ordinary invoice, and nothing fails: the row balances. provider_credit_notes.json holds
the suite's payloads in each provider's wire format (Fortnox states the sales flag as the string "true"), under:
- flaggedCredit: a credit note as the provider flags it, absent when no flag is documented;
- negativeTotal: a negative payable total without any flag, the only signal of a provider that documents none and of
  Fortnox's list form;
- ordinary: an ordinary invoice, never typed 381;
- creditedOriginal: the invoice after it has been credited, where the provider marks that on the original; it keeps its
  positive amounts, and typing it 381 would reverse the sign of a real receivable;
- statedSign and expectedRef: the sign the provider states a credit note's total with, and the invoice it credits."""

import json
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest
from api.migration_providers.provider_dto import CREDIT_NOTE_TYPE_CODE, ResourceType

type Dto = dict[str, Any]
type Case = dict[str, Any]

_CONTRACT: dict[str, list[Case]] = json.loads((Path(__file__).parent / "provider_credit_notes.json").read_text())
SALES, SUPPLIER = _CONTRACT["sales"], _CONTRACT["supplier"]

_SALES_RESOURCES = (ResourceType.SALES_INVOICES, ResourceType.CREDIT_NOTES)
_CONFIGS = {
  "fortnox": "FORTNOX_RESOURCE_CONFIGS",
  "visma": "VISMA_RESOURCE_CONFIGS",
  "bokio": "BOKIO_RESOURCE_CONFIGS",
  "briox": "BRIOX_RESOURCE_CONFIGS",
  "bjornlunden": "BL_RESOURCE_CONFIGS",
  "wint": "WINT_RESOURCE_CONFIGS",
}
_UNPORTED = ("fortnox", "visma", "wint")
"""Providers whose mapper and config wait for their port: import_export.api.14 part 2 (Fortnox), import_export.api.15."""


def _marks(provider: str) -> tuple[pytest.MarkDecorator, ...]:
  return (pytest.mark.needs_stub(f"api.migration_providers.{provider}_mapper"),) if provider in _UNPORTED else ()


def _cases(*needed: str) -> pytest.MarkDecorator:
  return pytest.mark.parametrize(
    "case", [pytest.param(case, id=case["mapper"], marks=_marks(case["provider"])) for case in SALES + SUPPLIER if all(case.get(key) for key in needed)]
  )


def _map(case: Case, payload: dict[str, Any]) -> Dto:
  return getattr(import_module(f"api.migration_providers.{case['provider']}_mapper"), case["mapper"])(payload)


class TestEveryMapper:
  @pytest.mark.parametrize("provider", [pytest.param(name, marks=_marks(name)) for name in _CONFIGS])
  def test_has_a_case_for_every_mapper_a_provider_registers(self, provider: str) -> None:
    configs = getattr(import_module(f"api.migration_providers.{provider}_config"), _CONFIGS[provider])
    for cases, resources in ((SALES, _SALES_RESOURCES), (SUPPLIER, (ResourceType.SUPPLIER_INVOICES,))):
      registered = [configs[resource].mapper.__name__ for resource in resources if resource in configs]
      assert registered == [case["mapper"] for case in cases if case["provider"] == provider]

  def test_covers_seven_sales_mappers_and_five_supplier_mappers(self) -> None:
    assert (len(SALES), len(SUPPLIER)) == (7, 5), "WINT registers no supplier invoices"

  def test_has_a_credit_note_for_every_mapper_and_the_negative_total_for_every_supplier_mapper(self) -> None:
    assert all("flaggedCredit" in case or "negativeTotal" in case for case in SALES)
    assert all("negativeTotal" in case for case in SUPPLIER)

  @_cases("flaggedCredit")
  def test_types_a_credit_note_the_provider_flags_as_381(self, case: Case) -> None:
    dto = _map(case, case["flaggedCredit"])
    assert dto["invoiceTypeCode"] == CREDIT_NOTE_TYPE_CODE
    assert dto["status"] in ("credited", "draft")

  @_cases("flaggedCredit")
  def test_states_the_credit_note_in_the_sign_the_importer_is_told_to_expect(self, case: Case) -> None:
    total = _map(case, case["flaggedCredit"])["legalMonetaryTotal"]["payableAmount"]["value"]
    assert total < 0 if case["statedSign"] == "negative" else total > 0

  @_cases("flaggedCredit")
  def test_names_the_credited_invoice_exactly_when_the_provider_does(self, case: Case) -> None:
    assert _map(case, case["flaggedCredit"]).get("creditedInvoiceRef") == case.get("expectedRef")

  @_cases("negativeTotal")
  def test_types_a_negative_payable_total_as_381_without_any_flag(self, case: Case) -> None:
    dto = _map(case, case["negativeTotal"])
    assert dto["invoiceTypeCode"] == CREDIT_NOTE_TYPE_CODE
    assert dto["status"] in ("credited", "draft")

  @_cases("ordinary")
  def test_leaves_an_ordinary_invoice_untyped_and_without_a_credited_reference(self, case: Case) -> None:
    dto = _map(case, case["ordinary"])
    assert (dto.get("invoiceTypeCode"), dto.get("creditedInvoiceRef")) == (None, None)

  @_cases("creditedOriginal")
  def test_never_types_the_credited_original_as_a_credit_note(self, case: Case) -> None:
    dto = _map(case, case["creditedOriginal"])
    assert (dto.get("invoiceTypeCode"), dto.get("creditedInvoiceRef")) == (None, None)
    assert dto["legalMonetaryTotal"]["payableAmount"]["value"] > 0


def _fortnox(case: Case, payload: str, **over: Any) -> Dto:
  return _map(case, case[payload] | over)


@pytest.mark.needs_stub("api.migration_providers.fortnox_mapper")
class TestFortnoxSalesCreditOnTheWire:
  case = SALES[0]

  @pytest.mark.parametrize("flag", ["true", "True", True])
  def test_reads_the_flag_as_fortnox_serialises_it_and_as_its_docs_describe_it(self, flag: object) -> None:
    dto = _fortnox(self.case, "flaggedCredit", Credit=flag, Total=0, Net=0, TotalVAT=0)
    assert (dto["invoiceTypeCode"], dto["status"]) == (CREDIT_NOTE_TYPE_CODE, "credited")

  @pytest.mark.parametrize("flag", ["false", False, None, 0])
  def test_reads_anything_else_as_no_credit_note(self, flag: object) -> None:
    assert _fortnox(self.case, "ordinary", Credit=flag).get("invoiceTypeCode") is None

  def test_reads_the_reference_as_a_number_too(self) -> None:
    assert _fortnox(self.case, "flaggedCredit", CreditInvoiceReference=1038)["creditedInvoiceRef"] == {"id": "1038", "invoiceNumber": "1038"}

  @pytest.mark.parametrize("reference", ["0", 0, "", None, pytest.param("1043", id="its own number")])
  def test_ignores_an_empty_reference_and_one_to_itself(self, reference: object) -> None:
    assert _fortnox(self.case, "flaggedCredit", CreditInvoiceReference=reference).get("creditedInvoiceRef") is None


@pytest.mark.needs_stub("api.migration_providers.fortnox_mapper")
class TestFortnoxSupplierCreditOnTheWire:
  case = SUPPLIER[0]

  @pytest.mark.parametrize("flag", [True, "true", "True"])
  def test_reads_the_flag_as_a_boolean_or_a_string(self, flag: object) -> None:
    dto = _fortnox(self.case, "flaggedCredit", Credit=flag, Total=0, VAT=0)
    assert (dto["invoiceTypeCode"], dto["status"]) == (CREDIT_NOTE_TYPE_CODE, "credited")

  def test_reads_a_negative_total_stated_as_a_string(self) -> None:
    unflagged = {key: value for key, value in self.case["flaggedCredit"].items() if key != "Credit"}
    assert _map(self.case, unflagged | {"Total": "-1250.00"})["invoiceTypeCode"] == CREDIT_NOTE_TYPE_CODE

  @pytest.mark.parametrize("flag", ["false", False, None, 0])
  def test_reads_anything_else_as_no_credit_note(self, flag: object) -> None:
    assert _fortnox(self.case, "ordinary", Credit=flag).get("invoiceTypeCode") is None

  def test_reads_the_reference_as_a_string_too(self) -> None:
    assert _fortnox(self.case, "flaggedCredit", CreditReference="311")["creditedInvoiceRef"] == {"id": "311", "invoiceNumber": "311"}

  @pytest.mark.parametrize("reference", ["0", 0, "", None, pytest.param("312", id="its own number"), pytest.param(312, id="its own number as a number")])
  def test_ignores_an_empty_reference_and_one_to_itself(self, reference: object) -> None:
    assert _fortnox(self.case, "flaggedCredit", CreditReference=reference).get("creditedInvoiceRef") is None

  def test_a_cancelled_credit_invoice_stays_cancelled(self) -> None:
    assert _fortnox(self.case, "flaggedCredit", Cancelled=True)["status"] == "cancelled"
