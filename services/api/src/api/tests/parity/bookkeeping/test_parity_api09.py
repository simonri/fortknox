"""bookkeeping.api.09 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api09.py:

- api.bookkeeping.vat_entries: REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS, DEFAULT_REVERSE_CHARGE_KIND,
  RC_BASIS_OFFSET_ACCOUNT, the RC_BASIS_ACCOUNTS / REVERSE_CHARGE_VAT_ACCOUNTS / GENERATED_VAT_ACCOUNTS sets and their
  predicates (is_reverse_charge_basis_account, is_reverse_charge_basis_leg, is_reverse_charge_vat_account,
  is_generated_vat_account) over a dense account corpus, is_reverse_charge_kind,
  reverse_charge_kind_ruta, reverse_charge_kind_for_supplier_type, get_vat_rate, resolve_reverse_charge_rate,
  cost_account_reports_rc_basis (with and without the chart row), generate_sales_vat_lines,
  generate_reverse_charge_purchase_lines, generate_reverse_charge_basis_lines, generate_input_vat_line,
  extract_net_amount, extract_vat_amount;
- api.bookkeeping.vat_registration: NO_VAT_TREATMENT, is_not_vat_registered, vat_treatment_for_registration, seller_vat_is_cost,
  fold_seller_vat_into_cost, seller_vat_as_cost_note;
- api.bookkeeping.voucher_series_resolver: VOUCHER_SERIES_PRESETS, voucher_series_label,
  build_voucher_series_options, is_standard_voucher_series_map, resolve_default_series_for_source,
  apply_default_series_to_map, format_voucher, parse_voucher.

The amount functions keep the TS's doubles: the recorded amounts go in as floats (the doubles JS read) and their
floats come back as the Decimal of their shortest digits (what JS wrote), so the comparison is still exact.
parse_voucher's int is the exact value of the double parseInt produced, so it is compared as that double (JS wrote
1e+25 for the double whose exact value is 10000000000000000905969664).
"""

import dataclasses
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  GENERATED_VAT_ACCOUNTS,
  RC_BASIS_ACCOUNTS,
  RC_BASIS_OFFSET_ACCOUNT,
  REVERSE_CHARGE_KINDS,
  REVERSE_CHARGE_TREATMENT_KINDS,
  REVERSE_CHARGE_VAT_ACCOUNTS,
  cost_account_reports_rc_basis,
  extract_net_amount,
  extract_vat_amount,
  generate_input_vat_line,
  generate_reverse_charge_basis_lines,
  generate_reverse_charge_purchase_lines,
  generate_sales_vat_lines,
  get_vat_rate,
  is_generated_vat_account,
  is_reverse_charge_basis_account,
  is_reverse_charge_basis_leg,
  is_reverse_charge_kind,
  is_reverse_charge_vat_account,
  resolve_reverse_charge_rate,
  reverse_charge_kind_for_supplier_type,
  reverse_charge_kind_ruta,
)
from api.bookkeeping.vat_registration import (
  NO_VAT_TREATMENT,
  fold_seller_vat_into_cost,
  is_not_vat_registered,
  seller_vat_as_cost_note,
  seller_vat_is_cost,
  vat_treatment_for_registration,
)
from api.bookkeeping.voucher_series_resolver import (
  VOUCHER_SERIES_PRESETS,
  apply_default_series_to_map,
  build_voucher_series_options,
  format_voucher,
  is_standard_voucher_series_map,
  parse_voucher,
  resolve_default_series_for_source,
  voucher_series_label,
)
from api.common.js_error import UNDEFINED
from api.money import from_double
from api.tests.parity.conftest import UNDEFINED as FIXTURE_UNDEFINED


def _to_float(value: Any) -> Any:
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: _to_float(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_to_float(v) for v in value]
  return value


def _from_float(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _from_float(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_from_float(v) for v in value]
  return value


def _defined(value: Any) -> Any:
  # The fixture decoder has its own `undefined` sentinel, apart from the js_error one (and pytest may load conftest twice).
  fixture_undefined = value is FIXTURE_UNDEFINED or (type(value).__name__ == type(FIXTURE_UNDEFINED).__name__ and repr(value) == "UNDEFINED")
  return None if value is UNDEFINED or fixture_undefined else value


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  def values() -> dict[str, Any]:
    return {
      "REVERSE_CHARGE_KINDS": list(REVERSE_CHARGE_KINDS),
      "DEFAULT_REVERSE_CHARGE_KIND": DEFAULT_REVERSE_CHARGE_KIND,
      "RC_BASIS_ACCOUNTS": sorted(RC_BASIS_ACCOUNTS),
      "RC_BASIS_OFFSET_ACCOUNT": RC_BASIS_OFFSET_ACCOUNT,
      "REVERSE_CHARGE_VAT_ACCOUNTS": sorted(REVERSE_CHARGE_VAT_ACCOUNTS),
      "GENERATED_VAT_ACCOUNTS": sorted(GENERATED_VAT_ACCOUNTS),
      "NO_VAT_TREATMENT": NO_VAT_TREATMENT,
      "REVERSE_CHARGE_TREATMENT_KINDS": [[k, v] for k, v in REVERSE_CHARGE_TREATMENT_KINDS.items()],
      "VOUCHER_SERIES_PRESETS": [[p["letter"], p["label"]] for p in VOUCHER_SERIES_PRESETS],
    }

  assert_parity(values, parity_fixture("bookkeeping/api09_owner_values.expected.json.gz"))


def test_is_reverse_charge_kind_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_reverse_charge_kind, parity_fixture("bookkeeping/api09_is_reverse_charge_kind.expected.json.gz"))


def test_reverse_charge_kind_ruta_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(reverse_charge_kind_ruta, parity_fixture("bookkeeping/api09_reverse_charge_kind_ruta.expected.json.gz"))


def test_seller_vat_is_cost_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(seller_vat_is_cost, parity_fixture("bookkeeping/api09_seller_vat_is_cost.expected.json.gz"))


def test_fold_seller_vat_into_cost_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda lines: _from_float(dict(fold_seller_vat_into_cost(_to_float(lines)))), parity_fixture("bookkeeping/api09_fold_seller_vat.expected.json.gz")
  )


def test_seller_vat_as_cost_note_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda vat, payable: seller_vat_as_cost_note(_to_float(vat), _to_float(payable)), parity_fixture("bookkeeping/api09_seller_vat_note.expected.json.gz")
  )


def test_voucher_series_label_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda letter, labels, omit: voucher_series_label(letter) if omit else voucher_series_label(letter, labels),
    parity_fixture("bookkeeping/api09_voucher_series_label.expected.json.gz"),
  )


def test_build_voucher_series_options_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(build_voucher_series_options, parity_fixture("bookkeeping/api09_voucher_series_options.expected.json.gz"))


def test_is_standard_voucher_series_map_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_standard_voucher_series_map, parity_fixture("bookkeeping/api09_is_standard_series_map.expected.json.gz"))


def test_apply_default_series_to_map_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(apply_default_series_to_map, parity_fixture("bookkeeping/api09_apply_default_series.expected.json.gz"))


def test_format_voucher_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda entry: format_voucher({k: _defined(v) for k, v in entry.items()}), parity_fixture("bookkeeping/api09_format_voucher.expected.json.gz"))


def _floats_in_out(fn: Any) -> Any:
  """`fn` over the recorded args as the doubles JS read, its floats back as the Decimal of their shortest digits."""
  return lambda *args: _from_float(fn(*_to_float(list(args))))


def test_get_vat_rate_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_floats_in_out(get_vat_rate), parity_fixture("bookkeeping/api09_get_vat_rate.expected.json.gz"))


def test_resolve_reverse_charge_rate_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_floats_in_out(resolve_reverse_charge_rate), parity_fixture("bookkeeping/api09_resolve_reverse_charge_rate.expected.json.gz"))


def test_reverse_charge_kind_for_supplier_type_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(reverse_charge_kind_for_supplier_type, parity_fixture("bookkeeping/api09_reverse_charge_kind_for_supplier_type.expected.json.gz"))


def test_cost_account_reports_rc_basis_without_row_matches_ts(parity_fixture, assert_parity) -> None:
  # The no-row call (accountVatTreatment undefined): the 44xx/45xx range stands in.
  assert_parity(cost_account_reports_rc_basis, parity_fixture("bookkeeping/api09_cost_account_reports_rc_basis.expected.json.gz"))


@pytest.mark.needs_stub("src/lib/vat/account-vat-treatment.ts:isAccountVatTreatment")
def test_cost_account_reports_rc_basis_with_row_matches_ts(parity_fixture, assert_parity) -> None:
  # The chart row's default_vat_treatment decides through the vat module's isAccountVatTreatment and
  # resolveVatTreatmentRuta, PortStubs until vat lands.
  assert_parity(cost_account_reports_rc_basis, parity_fixture("bookkeeping/api09_cost_account_reports_rc_basis_row.expected.json.gz"))


def test_generate_sales_vat_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    _floats_in_out(
      lambda config: generate_sales_vat_lines(vat_treatment=config["vatTreatment"], base_amount=config["baseAmount"], direction=config["direction"])
    ),
    parity_fixture("bookkeeping/api09_sales_vat_lines.expected.json.gz"),
  )


def test_generate_reverse_charge_purchase_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(
    _floats_in_out(lambda p: generate_reverse_charge_purchase_lines(base=p["base"], kind=p["kind"], rate=p.get("rate"), basis_base=p.get("basisBase"))),
    parity_fixture("bookkeeping/api09_rc_purchase_lines.expected.json.gz"),
  )


def test_generate_reverse_charge_basis_lines_matches_ts(parity_fixture, assert_parity) -> None:
  # An undefined rate is the TS `vatRate = 0.25` default, which the port reads from None. The export is gone at
  # f55bc8614, so the recording stays at b0b481b9d without its base of half an öre (1.005), which the pin's basis pair
  # rounds up (api09_rc_purchase_lines holds that).
  fixture = parity_fixture("bookkeeping/api09_rc_basis_lines.expected.json.gz")
  fixture = dataclasses.replace(fixture, cases=[case for case in fixture.cases if case.args[0] != Decimal("1.005")])
  assert len(fixture.cases) > 300
  assert_parity(_floats_in_out(lambda base, rate, supplier_type: generate_reverse_charge_basis_lines(base, _defined(rate), supplier_type)), fixture)


def test_generate_input_vat_line_matches_ts(parity_fixture, assert_parity) -> None:
  # A one-arg case is the call with the rate left out (the 25 % default).
  assert_parity(_floats_in_out(generate_input_vat_line), parity_fixture("bookkeeping/api09_input_vat_line.expected.json.gz"))


def test_extract_net_amount_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_floats_in_out(extract_net_amount), parity_fixture("bookkeeping/api09_extract_net_amount.expected.json.gz"))


def test_extract_vat_amount_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_floats_in_out(extract_vat_amount), parity_fixture("bookkeeping/api09_extract_vat_amount.expected.json.gz"))


def test_is_not_vat_registered_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(is_not_vat_registered, parity_fixture("bookkeeping/api09_is_not_vat_registered.expected.json.gz"))


def test_vat_treatment_for_registration_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(vat_treatment_for_registration, parity_fixture("bookkeeping/api09_vat_treatment_for_registration.expected.json.gz"))


def test_parse_voucher_matches_ts(parity_fixture, assert_parity) -> None:
  def parse(text: Any) -> Any:
    voucher = parse_voucher(text)
    return None if voucher is None else {"series": voucher[0], "number": from_double(float(voucher[1]))}

  assert_parity(parse, parity_fixture("bookkeeping/api09_parse_voucher.expected.json.gz"))


def test_resolve_default_series_for_source_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_default_series_for_source, parity_fixture("bookkeeping/api09_resolve_default_series.expected.json.gz"))


@pytest.mark.parametrize(
  ("predicate", "fixture"),
  [
    (is_reverse_charge_basis_account, "api09_is_rc_basis_account"),
    (is_reverse_charge_basis_leg, "api09_is_rc_basis_leg"),
    (is_reverse_charge_vat_account, "api09_is_rc_vat_account"),
    (is_generated_vat_account, "api09_is_generated_vat_account"),
  ],
)
def test_account_set_predicates_match_ts(parity_fixture, assert_parity, predicate: Any, fixture: str) -> None:
  assert_parity(predicate, parity_fixture(f"bookkeeping/{fixture}.expected.json.gz"))
