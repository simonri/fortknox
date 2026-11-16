"""The ledger entry points other modules import (PLAN 4.10) are the real ports, not stubs.

The bookkeeping engine calls `dimensions.X` / `currency.X` through `from api.dimensions import service as dimensions`
and `from api.accounts import service as currency`; each name must resolve to ledger.api.08's implementation.
"""

import pytest
from api.accounts import service as accounts_service
from api.currency import currency_utils
from api.dimensions import carry, resolver, rules
from api.dimensions import service as dimensions_service

DIMENSION_REEXPORTS = [
  (resolver, "normalize_line_dimensions"),
  (resolver, "coerce_dimensions_bag"),
  (resolver, "validate_entry_dimensions"),
  (rules, "fetch_active_dimension_rules"),
  (rules, "apply_dimension_rules"),
  (rules, "assert_mandatory_dimensions"),
  (rules, "is_dimension_rule_exempt_source"),
  (rules, "is_dimension_validation_exempt_source"),
  (carry, "carries_object_balances"),
  (carry, "fetch_accumulating_dimensions"),
  (carry, "split_balance_lines"),
]


@pytest.mark.parametrize(("module", "name"), DIMENSION_REEXPORTS, ids=[n for _, n in DIMENSION_REEXPORTS])
def test_dimensions_service_reexports_the_port(module, name):
  assert getattr(dimensions_service, name) is getattr(module, name)
  assert name in dimensions_service.__all__


def test_accounts_service_reexports_resolve_sek_amount_or_null():
  assert accounts_service.resolve_sek_amount_or_null is currency_utils.resolve_sek_amount_or_null
  assert "resolve_sek_amount_or_null" in accounts_service.__all__
