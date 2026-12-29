"""The Björn Lundén mappers against Accounted's (docs/port/tools/parity/record_import_export_bjornlunden_mapper.py)."""

from typing import Any

from api.migration_providers import bjornlunden_mapper
from api.migration_providers.bjornlunden_config import BL_RESOURCE_CONFIGS
from api.migration_providers.provider_dto import ResourceType
from api.tests.import_export.provider_dtos import provider_dto
from api.tests.import_export.provider_wires import WIRES

_MAPPERS = {
  "salesInvoice": bjornlunden_mapper.map_bl_to_sales_invoice,
  "supplierInvoice": bjornlunden_mapper.map_bl_to_supplier_invoice,
  "customer": bjornlunden_mapper.map_bl_to_customer,
  "supplier": bjornlunden_mapper.map_bl_to_supplier,
  "journal": bjornlunden_mapper.map_bl_to_journal,
  "account": bjornlunden_mapper.map_bl_to_accounting_account,
  "company": bjornlunden_mapper.map_bl_to_company_information,
}


def _defined(value: Any) -> Any:
  """JSON.stringify writes NaN (payment terms that are no number) as null."""
  terms = value.get("defaultPaymentTermsDays")
  return {**value, "defaultPaymentTermsDays": None} if terms is not None and terms.is_nan() else value


def test_every_mapper(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(lambda name, raw: _defined(_MAPPERS[name](raw)), parity_fixture("import_export/bjornlunden_mapper.expected.json.gz"))


def test_the_payloads_the_entity_mapper_suites_import() -> None:
  names = [name for name, (mapper, _) in WIRES.items() if mapper.startswith("bjornlunden.")]
  assert len(names) == 8
  for name in names:
    mapper, wire = WIRES[name]
    assert _MAPPERS[mapper.removeprefix("bjornlunden.")](wire) == provider_dto(name)


def test_each_resource_has_its_mapper() -> None:
  resources = {
    ResourceType.SALES_INVOICES: "salesInvoice",
    ResourceType.SUPPLIER_INVOICES: "supplierInvoice",
    ResourceType.CUSTOMERS: "customer",
    ResourceType.SUPPLIERS: "supplier",
    ResourceType.JOURNALS: "journal",
    ResourceType.ACCOUNTING_ACCOUNTS: "account",
    ResourceType.COMPANY_INFORMATION: "company",
  }
  assert {resource: config.mapper for resource, config in BL_RESOURCE_CONFIGS.items()} == {resource: _MAPPERS[name] for resource, name in resources.items()}
