"""bookkeeping.api.09 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_api09.py:

- api.bookkeeping.vat_entries: REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS, is_reverse_charge_kind,
  reverse_charge_kind_ruta;
- api.bookkeeping.vat_registration: seller_vat_is_cost, fold_seller_vat_into_cost, seller_vat_as_cost_note;
- api.bookkeeping.voucher_series_resolver: VOUCHER_SERIES_PRESETS, voucher_series_label,
  build_voucher_series_options, is_standard_voucher_series_map, apply_default_series_to_map, format_voucher.

fold_seller_vat_into_cost keeps the TS's doubles: the recorded amounts go in as floats (the doubles JS read) and its
floats come back as the Decimal of their shortest digits (what JS wrote), so the comparison is still exact.
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.vat_entries import REVERSE_CHARGE_KINDS, REVERSE_CHARGE_TREATMENT_KINDS, is_reverse_charge_kind, reverse_charge_kind_ruta
from api.bookkeeping.vat_registration import fold_seller_vat_into_cost, seller_vat_as_cost_note, seller_vat_is_cost
from api.bookkeeping.voucher_series_resolver import (
  VOUCHER_SERIES_PRESETS,
  apply_default_series_to_map,
  build_voucher_series_options,
  format_voucher,
  is_standard_voucher_series_map,
  voucher_series_label,
)
from api.common.js_error import UNDEFINED
from api.money import from_double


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
  return None if value is UNDEFINED else value


def test_owner_values_match_ts(parity_fixture, assert_parity) -> None:
  def values() -> dict[str, Any]:
    return {
      "REVERSE_CHARGE_KINDS": list(REVERSE_CHARGE_KINDS),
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
