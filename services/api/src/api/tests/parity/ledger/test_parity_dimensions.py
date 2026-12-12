"""The dimension helpers and the currency helpers of ledger.api.08 against Node (fixtures from
docs/port/tools/parity/record_ledger_dimensions.py): the resolver's normalization, coercion, merge and bag keys, the
year-boundary carry (bag key, the 26xx rule, the per-object balance split), the Swedish dimension error messages, the
default/fixed/required rule layer, the SEK conversion ladder and the supplier-invoice SEK columns."""

from typing import Any

from api.currency.currency_utils import (
  build_currency_metadata,
  is_kronor_currency,
  is_ledger_currency,
  resolve_sek_amount,
  resolve_sek_amount_or_null,
  sek_of_foreign,
)
from api.currency.supplier_invoice_rate import supplier_invoice_sek_amounts
from api.dimensions.carry import carries_object_balances, dimension_bag_key, split_balance_lines
from api.dimensions.errors import (
  DimensionValidationError,
  MandatoryDimensionMissingError,
  format_dimension_validation_issues,
  format_mandatory_dimension_violation,
)
from api.dimensions.resolver import coerce_dimensions_bag, dimensions_bag_key, merge_dimension_bags, normalize_line_dimensions
from api.dimensions.rules import apply_dimension_rules, assert_mandatory_dimensions


def _none(value: Any) -> Any:
  """A recorded `undefined` argument as None (the parity conftest's marker, matched by type: pytest loads conftest
  under its own module name)."""
  return None if type(value).__name__ == "_Undefined" else value


def _all_none(args: list[Any]) -> list[Any]:
  return [_none(a) for a in args]


def test_normalize_line_dimensions(parity_fixture, assert_parity) -> None:
  assert_parity(normalize_line_dimensions, parity_fixture("ledger/normalize_line_dimensions.expected.json.gz"))


def test_coerce_dimensions_bag(parity_fixture, assert_parity) -> None:
  assert_parity(coerce_dimensions_bag, parity_fixture("ledger/coerce_dimensions_bag.expected.json.gz"), args=_all_none)


def test_merge_dimension_bags(parity_fixture, assert_parity) -> None:
  assert_parity(merge_dimension_bags, parity_fixture("ledger/merge_dimension_bags.expected.json.gz"), args=_all_none)


def test_dimensions_bag_key(parity_fixture, assert_parity) -> None:
  assert_parity(dimensions_bag_key, parity_fixture("ledger/dimensions_bag_key.expected.json.gz"), args=_all_none)


def test_dimension_bag_key(parity_fixture, assert_parity) -> None:
  assert_parity(dimension_bag_key, parity_fixture("ledger/dimension_bag_key.expected.json.gz"))


def test_carries_object_balances(parity_fixture, assert_parity) -> None:
  assert_parity(carries_object_balances, parity_fixture("ledger/carries_object_balances.expected.json.gz"))


def test_split_balance_lines(parity_fixture, assert_parity) -> None:
  assert_parity(split_balance_lines, parity_fixture("ledger/split_balance_lines.expected.json.gz"), args=_all_none)


def test_format_dimension_validation_issues(parity_fixture, assert_parity) -> None:
  assert_parity(format_dimension_validation_issues, parity_fixture("ledger/format_dimension_validation_issues.expected.json.gz"), args=_all_none)


def test_format_mandatory_dimension_violation(parity_fixture, assert_parity) -> None:
  assert_parity(format_mandatory_dimension_violation, parity_fixture("ledger/format_mandatory_dimension_violation.expected.json.gz"))


def _validation_error(issues: list[Any]) -> dict[str, Any]:
  error = DimensionValidationError(issues)
  return {"name": error.name, "code": error.code, "message": str(error), "issues": error.issues}


def test_dimension_validation_error(parity_fixture, assert_parity) -> None:
  assert_parity(_validation_error, parity_fixture("ledger/dimension_validation_error.expected.json.gz"))


def _mandatory_record(error: MandatoryDimensionMissingError) -> dict[str, Any]:
  return {"name": error.name, "code": error.code, "message": str(error), "violations": error.violations}


def test_mandatory_dimension_missing_error(parity_fixture, assert_parity) -> None:
  assert_parity(lambda v: _mandatory_record(MandatoryDimensionMissingError(v)), parity_fixture("ledger/mandatory_dimension_missing_error.expected.json.gz"))


def test_apply_dimension_rules(parity_fixture, assert_parity) -> None:
  assert_parity(apply_dimension_rules, parity_fixture("ledger/apply_dimension_rules.expected.json.gz"))


def _assert_outcome(lines: list[Any], rules: list[Any]) -> dict[str, Any] | None:
  try:
    assert_mandatory_dimensions(lines, rules)
  except MandatoryDimensionMissingError as error:
    return _mandatory_record(error)
  return None


def test_assert_mandatory_dimensions(parity_fixture, assert_parity) -> None:
  assert_parity(_assert_outcome, parity_fixture("ledger/assert_mandatory_dimensions.expected.json.gz"))


def test_resolve_sek_amount_or_null(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_sek_amount_or_null, parity_fixture("ledger/resolve_sek_amount_or_null.expected.json.gz"), args=_all_none)


def test_resolve_sek_amount(parity_fixture, assert_parity) -> None:
  assert_parity(resolve_sek_amount, parity_fixture("ledger/resolve_sek_amount.expected.json.gz"), args=_all_none)


def test_build_currency_metadata(parity_fixture, assert_parity) -> None:
  assert_parity(build_currency_metadata, parity_fixture("ledger/build_currency_metadata.expected.json.gz"), args=_all_none)


def test_sek_of_foreign(parity_fixture, assert_parity) -> None:
  assert_parity(sek_of_foreign, parity_fixture("ledger/sek_of_foreign.expected.json.gz"))


def test_is_kronor_currency(parity_fixture, assert_parity) -> None:
  assert_parity(is_kronor_currency, parity_fixture("ledger/is_kronor_currency.expected.json.gz"), args=_all_none)


def test_is_ledger_currency(parity_fixture, assert_parity) -> None:
  assert_parity(is_ledger_currency, parity_fixture("ledger/is_ledger_currency.expected.json.gz"), args=_all_none)


def test_supplier_invoice_sek_amounts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda rate, amounts: supplier_invoice_sek_amounts(rate, subtotal=amounts["subtotal"], vat_amount=amounts["vatAmount"], total=amounts["total"]),
    parity_fixture("ledger/supplier_invoice_sek_amounts.expected.json.gz"),
  )
