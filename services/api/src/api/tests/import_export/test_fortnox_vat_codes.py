"""Port of src/lib/providers/fortnox/__tests__/vat-codes.test.ts: a momskod translates for an account only when our treatment
files that account on the ruta the code names, and answers None everywhere else."""

import pytest
from api.migration_providers.fortnox_vat_codes import FORTNOX_VAT_CODES, fortnox_vat_code_to_treatment
from api.vat.account_vat_treatment import ACCOUNT_VAT_TREATMENTS, resolve_vat_treatment_ruta


@pytest.mark.parametrize(
  ("code", "account", "ruta", "treatment"),
  [
    ("MP1", "3001", "ruta05", "standard_25"),
    ("MP2", "3002", "ruta05", "reduced_12"),
    ("MP3", "3003", "ruta05", "reduced_6"),
    ("BVMB", "3211", "ruta07", "vmb"),
    ("HFS", "3913", "ruta08", "rental_voluntary"),
    ("VTEU", "3108", "ruta35", "reverse_charge_eu_goods"),
    ("E", "3105", "ruta36", "export_goods"),
    ("FTEU", "3308", "ruta39", "reverse_charge_eu_services"),
    ("ÖTEU", "3305", "ruta40", "export_services"),
    ("OTTU", "3231", "ruta41", "reverse_charge_domestic"),
    ("MF", "3004", "ruta42", "exempt"),
    ("IVEU", "4515", "ruta20", "reverse_charge_eu_goods"),
    ("ITEU", "4535", "ruta21", "reverse_charge_eu_services"),
    ("ITGLOB", "4531", "ruta22", "reverse_charge_non_eu_services"),
    ("IV", "4415", "ruta23", "reverse_charge_domestic"),
    ("IV", "4410", "ruta23", "reverse_charge_domestic"),
    ("IT", "4425", "ruta24", "reverse_charge_domestic"),
    ("IT", "4420", "ruta24", "reverse_charge_domestic"),
    ("IT", "6540", "ruta24", "reverse_charge_domestic"),
  ],
)
def test_a_code_lands_on_the_ruta_it_names(code: str, account: str, ruta: str, treatment: str) -> None:
  translated = fortnox_vat_code_to_treatment(code, account)
  assert translated == treatment
  mapping = resolve_vat_treatment_ruta(translated, int(account[0]), account)
  assert mapping is not None
  assert mapping["box"] == ruta


@pytest.mark.parametrize(("code", "account"), [("IT", "4610"), ("IT", "4010"), ("IV", "4425"), ("IV", "4420"), ("IV", "5410")])
def test_refuses_iv_and_it_where_we_file_the_account_on_the_other_of_rutor_23_and_24(code: str, account: str) -> None:
  assert fortnox_vat_code_to_treatment(code, account) is None


def test_normalises_case_and_whitespace() -> None:
  assert fortnox_vat_code_to_treatment(" mp1 ", "3001") == "standard_25"
  assert fortnox_vat_code_to_treatment("öteu", "3305") == "export_services"


def test_answers_none_for_blank_unknown_and_moms_account_codes() -> None:
  moms_accounts = ("U1", "U2", "U3", "I", "UOS1", "UEU1", "UTFU1", "UI25", "R1", "R2")
  without_a_treatment = ("UT", "3VEU", "3FEU", "BI")
  pairs = [(code, "3001") for code in (None, "", "MPX")]
  pairs += [(code, account) for code in moms_accounts for account in ("3001", "4010", "2611")]
  pairs += [(code, account) for code in without_a_treatment for account in ("3001", "4010")]
  assert [pair for pair in pairs if fortnox_vat_code_to_treatment(*pair) is not None] == []


@pytest.mark.parametrize(
  ("code", "account"),
  [
    ("MP1", "4010"),
    ("MF", "5010"),
    ("HFS", "6010"),
    ("ITGLOB", "3001"),
    ("IVEU", "3001"),
    ("VTEU", "4515"),
    ("OTTU", "4415"),
    ("MP1", "1930"),
    ("MP1", "2611"),
    ("IVEU", "7010"),
  ],
)
def test_refuses_a_code_whose_ruta_the_account_never_reaches(code: str, account: str) -> None:
  assert fortnox_vat_code_to_treatment(code, account) is None


def test_only_names_treatments_we_know() -> None:
  assert {treatment for treatment, _ in FORTNOX_VAT_CODES.values()} <= set(ACCOUNT_VAT_TREATMENTS)
