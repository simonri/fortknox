"""The classifier's rule set and its version (port of src/lib/documents/classify/rules.ts).

A model verdict carries the version that made it (document_classifications.rules_version). When a rule changes, bump
the version here and say which types the change can move: the classify cron then re-runs the model verdicts of those
types made under an older version, a bounded batch every run (requeue_stale_verdicts).

Why: fixes used to be forward-only. The six supplier invoices under Arcim's Kundfakturor (2026-09-27) were verdicts
from the 21st, three rule changes old, and nothing re-ran them; 569 documents in 58 companies sat in the wrong
invoice folder the same way.

Rows written before the column exists have no version. For those, `since` says when the rule for that type last
changed: a verdict older than that is stale, a newer one was made under the current rule and is left alone.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class RuleChange:
  # The types this change can move a document away from.
  types: tuple[str, ...]
  # When the rule for these types last changed (ISO). Verdicts without a version from before this are stale.
  since: str


@dataclass(frozen=True, slots=True)
class ClassifyRules:
  version: str
  changed: tuple[RuleChange, ...]


CLASSIFY_RULES = ClassifyRules(
  version="2026-09-27",
  changed=(
    # The verifikat decides an invoice's direction (2026-09-27), the inbox reading before that (09-24).
    RuleChange(types=("customer_invoice",), since="2026-09-27T09:03:00Z"),
    # A bill from an authority is a supplier invoice, not a decision (2026-09-25).
    RuleChange(types=("decision.skatteverket",), since="2026-09-25T13:17:00Z"),
    # A credit note is never other; what a document is stays apart from whom it is addressed to (2026-09-26).
    RuleChange(types=("other",), since="2026-09-26T13:00:00Z"),
  ),
)


def _iso(value: Any) -> str:
  """created_at as the string PostgREST returned and the TS compared; a datetime from the database is rendered the
  same way ('2026-09-21T20:00:00+00:00'), which compares like the TS string against `since`'s 'Z' form up to the
  seconds the cut-offs use."""
  if isinstance(value, datetime):
    return value.astimezone(UTC).isoformat()
  return str(value)


def is_stale_verdict(row: dict[str, Any], rules: ClassifyRules = CLASSIFY_RULES) -> bool:
  """A model verdict the current rules might change: made under another version, or, unversioned, before the rule
  for its type last changed."""
  change = next((c for c in rules.changed if row["doc_type"] in c.types), None)
  if change is None:
    return False
  if row.get("rules_version") is not None:
    return row["rules_version"] != rules.version
  return _iso(row["created_at"]) < change.since
