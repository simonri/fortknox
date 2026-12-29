"""The Visma and WINT mappers against Accounted's (docs/port/tools/parity/record_import_export_visma_wint.py)."""

from typing import Any

import pytest
from api.migration_providers import company_information, visma_mapper, wint_mapper
from api.migration_providers.provider_dto import ResourceType
from api.migration_providers.visma_config import VISMA_RESOURCE_CONFIGS
from api.migration_providers.wint_config import WINT_RESOURCE_CONFIGS
from api.tests.import_export.provider_dtos import as_json, provider_dto
from api.tests.import_export.provider_wires import WIRES

_MAPPERS = {
  "visma": {
    "salesInvoice": visma_mapper.map_visma_to_sales_invoice,
    "supplierInvoice": visma_mapper.map_visma_to_supplier_invoice,
    "customer": visma_mapper.map_visma_to_customer,
    "supplier": visma_mapper.map_visma_to_supplier,
    "journal": visma_mapper.map_visma_to_journal,
    "account": visma_mapper.map_visma_to_accounting_account,
    "company": company_information.map_visma_to_company_information,
  },
  "wint": {
    "salesInvoice": wint_mapper.map_wint_to_sales_invoice,
    "customer": wint_mapper.map_wint_to_customer,
    "account": wint_mapper.map_wint_to_accounting_account,
    "company": company_information.map_wint_to_company_information,
  },
}
_RESOURCES = {
  "salesInvoice": ResourceType.SALES_INVOICES,
  "supplierInvoice": ResourceType.SUPPLIER_INVOICES,
  "customer": ResourceType.CUSTOMERS,
  "supplier": ResourceType.SUPPLIERS,
  "journal": ResourceType.JOURNALS,
  "account": ResourceType.ACCOUNTING_ACCOUNTS,
  "company": ResourceType.COMPANY_INFORMATION,
}


@pytest.mark.parametrize("provider", _MAPPERS)
def test_every_mapper(parity_fixture: Any, assert_parity: Any, provider: str) -> None:
  mappers = _MAPPERS[provider]
  assert_parity(lambda name, raw: as_json(mappers[name](raw)), parity_fixture(f"import_export/{provider}_mapper.expected.json.gz"))


@pytest.mark.parametrize(("provider", "at_least"), [("visma", 12), ("wint", 2)])
def test_the_payloads_the_entity_mapper_suites_import(provider: str, at_least: int) -> None:
  names = [name for name, (mapper, _) in WIRES.items() if mapper.startswith(f"{provider}.")]
  assert len(names) >= at_least
  for name in names:
    mapper, wire = WIRES[name]
    dto = as_json(_MAPPERS[provider][mapper.removeprefix(f"{provider}.")](wire))
    assert dto | {"_raw": None} == provider_dto(name) | {"_raw": None}, name


@pytest.mark.parametrize(("provider", "configs"), [("visma", VISMA_RESOURCE_CONFIGS), ("wint", WINT_RESOURCE_CONFIGS)])
def test_each_resource_has_its_mapper(provider: str, configs: Any) -> None:
  assert {resource: config.mapper for resource, config in configs.items()} == {_RESOURCES[name]: mapper for name, mapper in _MAPPERS[provider].items()}
