"""Regler: the pure view of a counterparty template as a rule (port of src/lib/rules/model.ts).

The row is categorization_templates; this module derives the ladder position, the origin, the direction and the
"when -> then" tokens the pages translate. No database access. aliasPatterns, USER_SETTABLE_MODES and RuleMode were
ported early by bookkeeping.api.02 into rules_service.py (the match query uses them) and are re-exported here.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal

from api.bookkeeping.rules_service import USER_SETTABLE_MODES as USER_SETTABLE_MODES
from api.bookkeeping.rules_service import RuleMode as RuleMode
from api.bookkeeping.rules_service import alias_patterns as alias_patterns

type RuleOrigin = Literal["repetition", "confirmation", "import", "system"]
type RuleDirection = Literal["out", "in", "transfer", "unknown"]
type RuleTokenKind = Literal["counterparty", "direction", "account", "vat", "settlement", "category"]

# The steps of the trust ladder, in order. Paused sits beside step 2.
RULE_LADDER: tuple[RuleMode, ...] = ("proposed", "propose", "auto")

# Hits without a correction before a rule may book on its own.
AUTO_THRESHOLD = 5


@dataclass(frozen=True, slots=True)
class RuleToken:
  kind: RuleTokenKind
  value: str


def rule_origin(source: str | None) -> RuleOrigin:
  """Where a rule came from, in the user's terms."""
  if source == "sie_import":
    return "import"
  if source == "sni_default":
    return "system"
  if source == "auto_learned":
    return "repetition"
  return "confirmation"


# /^19\d\d$/: JS \d is ASCII.
_CASH_ACCOUNT = re.compile(r"^19[0-9][0-9]\Z")


def _is_cash_account(account: str) -> bool:
  return _CASH_ACCOUNT.match(account) is not None


def rule_direction(debit: str, credit: str) -> RuleDirection:
  """Money leaving (debit cost, credit bank), arriving, or moving between own accounts."""
  debit_cash = _is_cash_account(debit)
  credit_cash = _is_cash_account(credit)
  if debit_cash and credit_cash:
    return "transfer"
  if credit_cash:
    return "out"
  if debit_cash:
    return "in"
  return "unknown"


def rule_category_account(row: dict[str, Any]) -> str:
  """The account the rule categorises to: the non-cash side."""
  if rule_direction(row["debit_account"], row["credit_account"]) == "in":
    return row["credit_account"]
  return row["debit_account"]


def rule_when(row: dict[str, Any]) -> list[RuleToken]:
  """The "Om" side: what a transaction must look like."""
  tokens = [RuleToken("counterparty", row["counterparty_name"])]
  direction = rule_direction(row["debit_account"], row["credit_account"])
  if direction != "unknown":
    tokens.append(RuleToken("direction", direction))
  return tokens


def rule_then(row: dict[str, Any]) -> list[RuleToken]:
  """The "Gör" side: what the rule does with a match."""
  tokens = [RuleToken("account", rule_category_account(row))]
  if row.get("vat_treatment"):
    tokens.append(RuleToken("vat", row["vat_treatment"]))
  direction = rule_direction(row["debit_account"], row["credit_account"])
  tokens.append(RuleToken("settlement", row["debit_account"] if direction == "in" else row["credit_account"]))
  return tokens


def rule_step(mode: str) -> int:
  """0-based step on the ladder. A paused rule shows at the confirmed step; a mode off the ladder is -1 (indexOf)."""
  if mode == "paused":
    return 1
  return RULE_LADDER.index(mode) if mode in RULE_LADDER else -1  # type: ignore[arg-type]


def hits_until_auto(row: dict[str, Any], threshold: int = AUTO_THRESHOLD) -> int:
  """Clean hits (hits minus corrections) still needed before the auto step."""
  return max(0, threshold - (row["occurrence_count"] - row["corrections"]))


def postgrest_filter_value(value: str) -> str:
  """A value for a PostgREST filter, double-quoted with backslash escapes, so a period, comma or parenthesis inside a
  counterparty alias ("booking.com", "Restaurang Nunnan (Bageriet)") is read as text and never as filter syntax."""
  return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
