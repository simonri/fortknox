"""The value rule of an account dimension rule (account_dimension_rules, CHECK adr_value_presence): 'required'
carries no value, 'default' and 'fixed' carry the value they apply (port of src/lib/dimensions/rule-value.ts, ported
early by ledger.api.01). One sentence per violation, shared by the request schema (a create) and the rules service
(an update, checked against the rule's effective type). Pure."""

from typing import Literal, get_args

type DimensionRuleType = Literal["required", "default", "fixed"]
DIMENSION_RULE_TYPES: tuple[DimensionRuleType, ...] = get_args(DimensionRuleType.__value__)


def rule_value_problem(rule_type: DimensionRuleType, has_value: bool) -> str | None:
  """The Swedish sentence the user sees when the pair breaks the rule, else None."""
  if rule_type == "required" and has_value:
    return "En obligatorisk regel har inget värde: ta bort värdet eller välj Förval eller Låst."
  if rule_type != "required" and not has_value:
    return "Välj vilket värde regeln ska använda."
  return None
