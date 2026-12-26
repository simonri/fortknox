"""The two audit_log rows of one räkenskapsår decision read as one event (from src/lib/reports/behandlingshistorik.ts).

An unlock, a klarmarkering, its undoing and the owner's reopen of a year closed with a bokslut each leave the trigger's row, with
the whole period before and after and the credential that changed it, and the decision's own row, which names what was decided.
The report shows the decision row with the trigger row's actor. Both stay in audit_log."""

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from api.common.js_collation import root_collation_key
from api.reports.behandlingshistorik_values import Row, State, length, to_ms

TWIN_WINDOW_MS = 30_000
"""How far apart the two rows of one decision may lie; in production they are under a second apart."""

type PeriodDecisionKind = Literal["unlocked", "closed_externally", "reopened_externally", "reopened_by_owner"]

DECISION_PREFIX: dict[PeriodDecisionKind, str] = {
  "unlocked": "Period unlocked: ",
  "closed_externally": "Period marked as closed in previous system: ",
  "reopened_externally": "Period reopened, previous-system close undone: ",
  "reopened_by_owner": "Fiscal year reopened by the owner: ",
}
"""How a decision row opens its description. Any other row about the same change (a support script's) stays an event of its own."""

_NAMED_YEAR = re.compile(r"[^\r\n\u2028\u2029]*?\([0-9]{4}-[0-9]{2}-[0-9]{2} to [0-9]{4}-[0-9]{2}-[0-9]{2}\)")


@dataclass(slots=True)
class PeriodDecisionTwins:
  trigger_of: dict[str, Row] = field(default_factory=dict)
  """Decision row id → the trigger row of the same change."""
  folded: set[str] = field(default_factory=set)
  """Trigger rows the report shows through their decision row."""


def _is_trigger_row(row: Row) -> bool:
  """The trigger's row holds the whole period; a decision row only the fields it decided."""
  return isinstance((row["new_state"] or {}).get("id"), str)


def period_decision_kind(row: Row) -> PeriodDecisionKind | None:
  if row["table_name"] != "fiscal_periods" or row["action"] != "UPDATE" or _is_trigger_row(row):
    return None
  description = row["description"] or ""
  return next((kind for kind, prefix in DECISION_PREFIX.items() if description.startswith(prefix)), None)


def _makes_decision(trigger: Row, kind: PeriodDecisionKind) -> bool:
  """Whether the trigger row's change is the change a decision of this kind makes."""
  before, after = trigger["old_state"], trigger["new_state"]
  if not before or not after:
    return False
  unlocked = bool(before.get("locked_at")) and not after.get("locked_at")
  match kind:
    case "closed_externally":
      return after.get("closed_externally") is True and before.get("closed_externally") is not True
    case "reopened_externally":
      return before.get("closed_externally") is True and after.get("closed_externally") is not True
    case "unlocked":
      return unlocked and not before.get("is_closed")
    case "reopened_by_owner":
      # A year closed with a bokslut opened, or a reopen that stopped halfway resumed (its lock lifted).
      opened = before.get("is_closed") is True and after.get("is_closed") is not True
      return before.get("closed_externally") is not True and (opened or unlocked)


def _same_decided_values(decision: Row, trigger: Row) -> bool:
  """Every value the decision row records is the trigger row's for that column; timestamps compare as instants."""
  for side in ("old_state", "new_state"):
    whole: Mapping[str, Any] = trigger[side] or {}
    for column, value in (decision[side] or {}).items():
      if column not in whole or _strictly_equal(value, whole[column]):
        continue
      decided = to_ms(value)
      if math.isnan(decided) or decided != to_ms(whole[column]):
        return False
  return True


def _strictly_equal(a: Any, b: Any) -> bool:
  """`===` of two parsed JSON values: objects and arrays are never the same one."""
  return not isinstance(a, dict | list) and isinstance(a, bool) == isinstance(b, bool) and a == b


def pair_period_decision_rows(rows: Iterable[Row]) -> PeriodDecisionTwins:
  """Each decision row with the trigger row of the same change: the same period, a change of the decision's kind written at most a
  short while before it, with the values it repeats, which keep two quick unlocks of one year apart."""
  twins = PeriodDecisionTwins()
  triggers: dict[str, list[Row]] = {}
  decisions: list[tuple[Row, PeriodDecisionKind]] = []
  for row in rows:
    if row["table_name"] != "fiscal_periods" or not row["record_id"]:
      continue
    if _is_trigger_row(row):
      triggers.setdefault(row["record_id"], []).append(row)
    elif kind := period_decision_kind(row):
      decisions.append((row, kind))
  # Oldest first, so the pairs do not depend on the order the rows arrive in.
  decisions.sort(key=lambda d: (to_ms(d[0]["created_at"]), root_collation_key(d[0]["id"])))
  for row, kind in decisions:
    at, twin = to_ms(row["created_at"]), None
    for trigger in triggers.get(row["record_id"], []):
      # The decision row is written after the change it records, or in the same transaction.
      if not 0 <= at - to_ms(trigger["created_at"]) <= TWIN_WINDOW_MS or trigger["id"] in twins.folded:
        continue
      if not _makes_decision(trigger, kind) or not _same_decided_values(row, trigger):
        continue
      if twin is None or to_ms(trigger["created_at"]) > to_ms(twin["created_at"]):
        twin = trigger
    if twin is not None:
      twins.trigger_of[row["id"]] = twin
      twins.folded.add(twin["id"])
  return twins


def owner_reopen_details(after: State | None) -> list[str]:
  """What the owner's reopen records beside the change: the confirmation, the unsigned årsredovisning versions it replaced and the
  pending signatures that can no longer be given."""
  state = after or {}
  details: list[str] = []
  confirmation = state.get("confirmation")
  if isinstance(confirmation, dict) and confirmation.get("annual_report_not_signed_adopted_or_filed") is True:
    details.append("Ägaren bekräftade att årsredovisningen inte är undertecknad, fastställd på stämma eller inskickad")
  if state.get("resumed") is True:
    details.append("Året var redan öppet med bokslutsverifikatet kvar")
  if replaced := length(state.get("superseded_annual_report_version_ids")):
    details.append(f"Osignerade årsredovisningsversioner som ersattes: {replaced}")
  if voided := length(state.get("voided_signature_request_ids")):
    details.append(f"Väntande underskrifter som inte längre kan göras: {voided}")
  return details


def period_decision_object(row: Row, kind: PeriodDecisionKind) -> str | None:
  """The year by the decision's description, less its opening, for a decision row without its trigger row."""
  rest = (row["description"] or "").removeprefix(DECISION_PREFIX[kind])
  # The owner's reopen goes on after "name (start to end)" in English; the year is enough.
  year = _NAMED_YEAR.match(rest) if kind == "reopened_by_owner" else None
  return (year[0] if year else rest) or None
