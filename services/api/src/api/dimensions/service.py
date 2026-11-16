"""Dimension services: the entry points other modules import (PLAN 4.10).

Re-exported here: DIMENSION_RULE_TYPES and rule_value_problem (api.dimensions.rule_value, ledger.api.01), and from
ledger.api.08 DIMENSION_RULE_POLICY (api.dimensions.rule_policy), DimensionsBagSchema (api.dimensions.resolver) and
the typed dimension errors (api.dimensions.errors). The request schemas (lib/api/schemas.ts) import this module while
they load, so it imports only those dependency-free modules at the top.
"""

from typing import TYPE_CHECKING, Any
from uuid import UUID

from api.dimensions.errors import DimensionValidationError, MandatoryDimensionMissingError, format_dimension_validation_issues
from api.dimensions.resolver import DimensionsBagSchema
from api.dimensions.rule_policy import DIMENSION_RULE_POLICY, DimensionRulePolicy
from api.dimensions.rule_value import DIMENSION_RULE_TYPES, DimensionRuleType, rule_value_problem

if TYPE_CHECKING:
  from api.accounts.ops import OperationOutcome

__all__ = [
  "DIMENSION_RULE_POLICY",
  "DIMENSION_RULE_TYPES",
  "DimensionRulePolicy",
  "DimensionRuleType",
  "DimensionValidationError",
  "DimensionsBagSchema",
  "MandatoryDimensionMissingError",
  "format_dimension_validation_issues",
  "import_existing_dimension_codes",
  "rule_value_problem",
]


async def import_existing_dimension_codes(session: Any, company_id: UUID, log: Any) -> "OperationOutcome":
  """Register the dimension codes already on journal lines as archived values (ok with data {created}, or a
  failure code). The scan is api.dimensions.import_existing, imported here: the request schemas import this module
  before the error machinery it needs has loaded."""
  from api.accounts.ops import LedgerOperationContext
  from api.dimensions import import_existing

  return await import_existing.import_existing_dimension_codes(LedgerOperationContext(session=session, company_id=company_id, log=log))
