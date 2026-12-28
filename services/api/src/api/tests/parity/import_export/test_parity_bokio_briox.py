"""The Bokio and Briox mappers, and what a Bokio voucher proves about an invoice's VAT, against Accounted's
(docs/port/tools/parity/record_import_export_bokio_briox.py)."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers import bokio_mapper, briox_mapper
from api.migration_providers.bokio_attachments import BokioVoucherEvidence, BokioVoucherRef
from api.migration_providers.bokio_config import BOKIO_RESOURCE_CONFIGS
from api.migration_providers.bokio_supplier_evidence import enrich_bokio_supplier_invoice
from api.migration_providers.briox_config import BRIOX_RESOURCE_CONFIGS
from api.migration_providers.provider_dto import ResourceType
from api.tests.import_export.provider_dtos import provider_dto
from api.tests.import_export.provider_wires import WIRES

_BOKIO = {
  "salesInvoice": bokio_mapper.map_bokio_to_sales_invoice,
  "creditNote": bokio_mapper.map_bokio_to_credit_note,
  "supplierInvoice": bokio_mapper.map_bokio_to_supplier_invoice,
  "customer": bokio_mapper.map_bokio_to_customer,
  "supplier": bokio_mapper.map_bokio_to_supplier,
  "journal": bokio_mapper.map_bokio_to_journal,
  "account": bokio_mapper.map_bokio_to_accounting_account,
  "company": bokio_mapper.map_bokio_to_company_information,
}
_BRIOX = {
  "salesInvoice": briox_mapper.map_briox_to_sales_invoice,
  "supplierInvoice": briox_mapper.map_briox_to_supplier_invoice,
  "customer": briox_mapper.map_briox_to_customer,
  "supplier": briox_mapper.map_briox_to_supplier,
  "journal": briox_mapper.map_briox_to_journal,
  "account": briox_mapper.map_briox_to_accounting_account,
  "company": briox_mapper.map_briox_to_company_information,
}
_RESOURCES = {
  ResourceType.SALES_INVOICES: "salesInvoice",
  ResourceType.SUPPLIER_INVOICES: "supplierInvoice",
  ResourceType.CUSTOMERS: "customer",
  ResourceType.SUPPLIERS: "supplier",
  ResourceType.JOURNALS: "journal",
  ResourceType.ACCOUNTING_ACCOUNTS: "account",
  ResourceType.COMPANY_INFORMATION: "company",
}


def _as_json(value: Any) -> Any:
  """JSON.stringify writes NaN (a text where a number belongs) as null, and -0 as 0."""
  if isinstance(value, dict):
    return {key: _as_json(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_as_json(item) for item in value]
  if not isinstance(value, Decimal):
    return value
  return None if value.is_nan() else value or Decimal(0)


@pytest.mark.parametrize(("fixture", "mappers"), [("bokio_mapper", _BOKIO), ("briox_mapper", _BRIOX)])
def test_every_mapper(parity_fixture: Any, assert_parity: Any, fixture: str, mappers: dict[str, Any]) -> None:
  assert_parity(lambda name, raw: _as_json(mappers[name](raw)), parity_fixture(f"import_export/{fixture}.expected.json.gz"))


def _as_served(item: dict[str, Any]) -> dict[str, Any]:
  """A voucher row as Bokio's client reads it: json.loads gives a float where the fixture keeps the digits."""
  return {key: float(value) if isinstance(value, Decimal) else value for key, value in item.items()}


def _enriched(raw: dict[str, Any], entry: dict[str, Any] | None) -> dict[str, Any]:
  voucher = entry and BokioVoucherEvidence(
    id=entry["id"],
    ref=BokioVoucherRef(entry["series"], entry["number"], entry["date"]),
    items=[_as_served(item) for item in entry["items"]],
    reversing_journal_entry_id=entry["reversingJournalEntryId"],
    reversed_by_journal_entry_id=entry["reversedByJournalEntryId"],
  )
  return enrich_bokio_supplier_invoice(bokio_mapper.map_bokio_to_supplier_invoice(raw), voucher)


def test_the_evidence_of_a_bokio_voucher(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/bokio_supplier_evidence.expected.json.gz")
  assert_parity(lambda raw, entry: _as_json(_enriched(raw, entry)), fixture)
  evidence = [case.result["supplierEvidence"] for case in fixture.cases]
  assert {row["vatReason"] for row in evidence} == {
    "corroborated",
    "invalid_voucher",
    "invoice_net_mismatch",
    "missing_invoice_net",
    "no_invoice_vat",
    "payment_has_no_invoice_vat",
    "reversed_voucher",
    "unbalanced_voucher",
    "unsupported_invoice",
    "unsupported_vat_accounts",
    "voucher_amount_mismatch",
  }
  assert {(row["vatSource"], row["itemsComplete"]) for row in evidence} >= {("voucher", True), ("voucher", False), ("invoice_lines", True)}


def test_the_payloads_the_entity_mapper_suites_import() -> None:
  mappers = {
    **{f"bokio.{name}": mapper for name, mapper in _BOKIO.items()},
    **{f"briox.{name}": mapper for name, mapper in _BRIOX.items()},
    "bokio.enrichedSupplierInvoice": lambda raw: _enriched(raw, None),
  }
  names = [name for name, (mapper, _) in WIRES.items() if mapper in mappers]
  assert len(names) == 28
  for name in names:
    mapper, wire = WIRES[name]
    assert mappers[mapper](wire) == provider_dto(name), name


def test_each_resource_has_its_mapper() -> None:
  assert {resource: config.mapper for resource, config in BRIOX_RESOURCE_CONFIGS.items()} == {key: _BRIOX[name] for key, name in _RESOURCES.items()}
  bokio = {ResourceType.CREDIT_NOTES: "creditNote", **_RESOURCES}
  assert {resource: config.mapper for resource, config in BOKIO_RESOURCE_CONFIGS.items()} == {key: _BOKIO[name] for key, name in bokio.items()}
