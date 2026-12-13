"""Dimension services: the entry points other modules import (PLAN 4.10).

Re-exported here: DIMENSION_RULE_TYPES and rule_value_problem (api.dimensions.rule_value, ledger.api.01), and from
ledger.api.08 DIMENSION_RULE_POLICY (api.dimensions.rule_policy), DimensionsBagSchema with its DimensionKeySchema and
DimensionCodeSchema (api.dimensions.resolver) and the typed dimension errors (api.dimensions.errors). The request
schemas (lib/api/schemas.ts) import this module while they load, so at the top it imports only ledger modules that
import no api package which imports this module.

The bookkeeping engine (bookkeeping.api.01) reaches the line-dimension helpers as `dimensions.X` through this module:
normalize_line_dimensions, coerce_dimensions_bag and validate_entry_dimensions (api.dimensions.resolver),
fetch_active_dimension_rules, apply_dimension_rules, assert_mandatory_dimensions and the two exempt-source predicates
(api.dimensions.rules), and carries_object_balances, fetch_accumulating_dimensions and split_balance_lines
(api.dimensions.carry). All are ledger.api.08's ports, re-exported under the names bookkeeping's stubs used.
"""

from typing import TYPE_CHECKING, Any
from uuid import UUID

from api.dimensions.carry import carries_object_balances, fetch_accumulating_dimensions, split_balance_lines
from api.dimensions.errors import DimensionValidationError, MandatoryDimensionMissingError, format_dimension_validation_issues
from api.dimensions.resolver import (
  DimensionCodeSchema,
  DimensionKeySchema,
  DimensionsBagSchema,
  coerce_dimensions_bag,
  dimensions_bag_key,
  merge_dimension_bags,
  normalize_line_dimensions,
  validate_entry_dimensions,
)
from api.dimensions.rule_policy import DIMENSION_RULE_POLICY, DimensionRulePolicy
from api.dimensions.rule_value import DIMENSION_RULE_TYPES, DimensionRuleType, rule_value_problem
from api.dimensions.rules import (
  apply_dimension_rules,
  assert_mandatory_dimensions,
  fetch_active_dimension_rules,
  is_dimension_rule_exempt_source,
  is_dimension_validation_exempt_source,
)

if TYPE_CHECKING:
  from api.accounts.ops import OperationOutcome

__all__ = [
  "DIMENSION_RULE_POLICY",
  "DIMENSION_RULE_TYPES",
  "DimensionCodeSchema",
  "DimensionKeySchema",
  "DimensionRulePolicy",
  "DimensionRuleType",
  "DimensionValidationError",
  "DimensionsBagSchema",
  "MandatoryDimensionMissingError",
  "apply_dimension_rules",
  "assert_mandatory_dimensions",
  "carries_object_balances",
  "coerce_dimensions_bag",
  "dimensions_bag_key",
  "fetch_accumulating_dimensions",
  "fetch_active_dimension_rules",
  "format_dimension_validation_issues",
  "import_existing_dimension_codes",
  "is_dimension_rule_exempt_source",
  "is_dimension_validation_exempt_source",
  "merge_dimension_bags",
  "normalize_line_dimensions",
  "retag_line_dimensions",
  "rule_value_problem",
  "split_balance_lines",
  "validate_entry_dimensions",
]


async def import_existing_dimension_codes(session: Any, company_id: UUID, log: Any, *, user_id: UUID | None = None) -> "OperationOutcome":
  """Register the dimension codes already on journal lines as archived values (ok with data {created}, or a
  failure code); `user_id` is the actor its dimension_value.created events name. The scan is
  api.dimensions.import_existing, imported here: the request schemas import this module before the error machinery it
  needs has loaded."""
  from api.accounts.ops import LedgerOperationContext
  from api.dimensions import import_existing

  return await import_existing.import_existing_dimension_codes(LedgerOperationContext(session=session, company_id=company_id, log=log, user_id=user_id))


async def retag_line_dimensions(session: Any, company_id: Any, line_id: str, dimensions: dict[str, str], reason: str, user_id: Any = None) -> Any:
  """The retag_line_dimensions RPC (api.dimensions.retag_service), for bookkeeping's POST
  /bookkeeping/journal-entry-lines/{id}/retag: `{changed, log_id, old_dimensions?, new_dimensions?}`, or RetagRefused
  carrying the SQL's message and SQLSTATE. Imported here for the same load-order reason as above."""
  from api.dimensions.retag_service import retag_line_dimensions as port

  return await port(session, company_id, line_id, dimensions, reason, user_id)
