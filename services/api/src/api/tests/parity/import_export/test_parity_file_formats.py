"""Bank files and the source system's momskod against Accounted's
(docs/port/tools/parity/record_import_export_file_formats.py)."""

from decimal import Decimal
from typing import Any

import pytest
from api.migration_providers.fortnox_vat_codes import fortnox_vat_code_to_treatment
from api.sie.account_vat_treatment import apply_source_vat_codes
from api.sie.bank_file.formats import get_format
from api.sie.bank_file.formats.camt053 import CAMT053_FORMAT
from api.sie.bank_file.formats.generic_csv import parse_generic_csv
from api.sie.bank_file.types import BankFileFormatId, GenericCSVColumnMapping
from api.sie.rc_basis_pairs import rc_basis_pairs_by_account


def test_camt053_is_claimed_and_read_as_accounted_does(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(CAMT053_FORMAT.detect, parity_fixture("import_export/detect_camt053.expected.json.gz"))
  # A withdrawal of nothing is -0 there and 0 here.
  assert_parity(CAMT053_FORMAT.parse, parity_fixture("import_export/parse_camt053.expected.json.gz"), signed_zero=False)


def _read_bank_csv(format_id: BankFileFormatId, content: str, mapping: GenericCSVColumnMapping | None) -> dict[str, Any]:
  bank = get_format(format_id)
  assert bank is not None
  parsed = parse_generic_csv(content, mapping) if mapping else bank.parse(content)
  issues = [{**issue, "message": issue["message"].replace("filen i Fortknox", "filen i Accounted")} for issue in parsed["issues"]]
  return {"detected": bank.detect(content, "export.csv"), "parsed": {**parsed, "issues": issues}}


@pytest.mark.parametrize("recorded", ["read_bank_csv", "read_swedish_bank_csv", "read_wise_csv", "read_mynt_csv"])
def test_a_banks_csv_is_claimed_and_read_as_accounted_does(parity_fixture: Any, assert_parity: Any, recorded: str) -> None:
  assert_parity(_read_bank_csv, parity_fixture(f"import_export/{recorded}.expected.json.gz"), signed_zero=False)


def _source_vat_codes(vouchers: list[dict[str, Any]], mappings: list[dict[str, Any]], codes: dict[str, str]) -> list[dict[str, Any]]:
  pairs = rc_basis_pairs_by_account(vouchers)
  beside = [mapping | {"rcBasisPair": pairs[mapping["sourceAccount"]]} if mapping["sourceAccount"] in pairs else mapping for mapping in mappings]
  # A VAT rate is a JSON number here, a float and no money.
  return [
    {key: Decimal(str(value)) if isinstance(value, float) else value for key, value in row.items()}
    for row in apply_source_vat_codes(beside, codes, fortnox_vat_code_to_treatment)
  ]


def test_source_vat_codes(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(_source_vat_codes, parity_fixture("import_export/source_vat_codes.expected.json.gz"))
