"""The provider customer and supplier mappers against Accounted's
(docs/port/tools/parity/record_import_export_party_mappers.py)."""

from typing import Any

from api.migration_providers.entity_mapper import infer_type_from_party, invoice_stub_customer_type, map_customer, map_supplier, party_country
from api.salary.personnummer import decrypt_personnummer


def _customer(dto: dict[str, Any], provider: str | None) -> dict[str, Any]:
  row = map_customer(dto, "user", "company", provider)
  if row["personal_number"] is not None:
    row["personal_number"] = f"ENC({decrypt_personnummer(row['personal_number'])})"
  party, vat_number = dto["party"], dto.get("vatNumber")
  return {
    "row": row,
    "fromParty": infer_type_from_party(party, vat_number),
    "stub": invoice_stub_customer_type(party, vat_number),
    "country": party_country((party.get("postalAddress") or {}).get("countryCode")),
  }


def _supplier(dto: dict[str, Any], active_accounts: list[str]) -> dict[str, Any]:
  return map_supplier(dto, "user", "company", set(active_accounts))


def test_map_customer(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_customer, parity_fixture("import_export/map_customer.expected.json.gz"))


def test_map_supplier(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_supplier, parity_fixture("import_export/map_supplier.expected.json.gz"))
