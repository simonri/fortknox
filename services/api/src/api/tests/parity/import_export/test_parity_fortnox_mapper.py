"""The Fortnox mapper, and the booking voucher a provider names, against Accounted's
(docs/port/tools/parity/record_import_export_fortnox_mapper.py)."""

from decimal import Decimal
from typing import Any

from api.migration_providers import fortnox_mapper
from api.migration_providers.fortnox_config import FORTNOX_RESOURCE_CONFIGS
from api.migration_providers.provider_dto import ResourceType
from api.migration_providers.source_voucher import parse_source_voucher_ref, source_voucher_from_parts
from api.tests.import_export.provider_dtos import provider_dto
from api.tests.import_export.provider_wires import WIRES

_MAPPERS = {
  "salesInvoice": fortnox_mapper.map_fortnox_to_sales_invoice,
  "supplierInvoice": fortnox_mapper.map_fortnox_to_supplier_invoice,
  "customer": fortnox_mapper.map_fortnox_to_customer,
  "supplier": fortnox_mapper.map_fortnox_to_supplier,
  "journal": fortnox_mapper.map_fortnox_to_journal,
  "account": fortnox_mapper.map_fortnox_to_accounting_account,
  "company": fortnox_mapper.map_fortnox_to_company_information,
  "notOpen": fortnox_mapper.fortnox_supplier_invoice_not_open,
  "settled": fortnox_mapper.fortnox_supplier_invoice_settled,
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
  """JSON.stringify writes NaN as null, and -0 as 0."""
  if isinstance(value, dict):
    return {key: _as_json(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_as_json(item) for item in value]
  if not isinstance(value, Decimal):
    return value
  return None if value.is_nan() else value or Decimal(0)


def test_every_mapper(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda name, raw: _as_json(_MAPPERS[name](raw)), parity_fixture("import_export/fortnox_mapper.expected.json.gz"))


def test_source_voucher(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("import_export/source_voucher.expected.json.gz")
  assert_parity(lambda value, series: [parse_source_voucher_ref(value), source_voucher_from_parts(series, value)], fixture)


def test_the_payloads_the_entity_mapper_suites_import() -> None:
  names = [name for name, (mapper, _) in WIRES.items() if mapper.startswith("fortnox.")]
  assert len(names) > 20
  for name in names:
    mapper, wire = WIRES[name]
    dto = _as_json(_MAPPERS[mapper.removeprefix("fortnox.")](wire))
    assert dto | {"_raw": None} == provider_dto(name) | {"_raw": None}, name


def test_each_resource_has_its_mapper() -> None:
  assert {resource: config.mapper for resource, config in FORTNOX_RESOURCE_CONFIGS.items()} == {key: _MAPPERS[name] for key, name in _RESOURCES.items()}
