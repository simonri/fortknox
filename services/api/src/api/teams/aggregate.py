"""Pure aggregation helpers for the byrå cockpit client list (port of src/lib/clients/aggregate.ts: ported early by
tenancy.api.01 for fetch_client_overview, completed by tenancy.api.02).

Per-company counting, next-deadline selection with the 14-day ACTION_NEEDED semantics of the deadline status engine,
and the urgency sort (overdue deadlines first, then the largest unbooked pile).
"""

import functools
import re
from collections.abc import Callable, Iterable
from typing import Any, Literal

from api.common.zod import js_trim
from api.deadlines import service as deadlines

type DeadlineUrgency = Literal["overdue", "action_needed", "upcoming"]


def client_bank_switch_from(state: dict[str, Any] | None) -> dict[str, Any] | None:
  """The cockpit's view of a company's bank switch campaign state (clientBankSwitchFrom, ported early by
  tenancy.delta.01): {state ('pending' | 'stopped' | 'uncovered' | 'done'), deadline, daysLeft, banks}. None when the
  company never had a bank feed to switch (no Enable Banking row left and no Open Payments connection), which the
  column shows as a dash rather than a false 'done'."""
  if not state:
    return None
  if len(state["pending"]) > 0:
    return {
      "state": "stopped" if state["passed"] else "pending",
      "deadline": state["deadline"],
      "daysLeft": state["days_left"],
      "banks": [p["bank_name"] for p in state["pending"]],
    }
  if len(state["uncovered"]) > 0:
    return {"state": "uncovered", "deadline": state["deadline"], "daysLeft": state["days_left"], "banks": [u["bank_name"] for u in state["uncovered"]]}
  if state["open_payments"] > 0:
    return {"state": "done", "deadline": state["deadline"], "daysLeft": state["days_left"], "banks": []}
  return None


def count_by_company(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
  counts: dict[str, int] = {}
  for row in rows:
    counts[row["company_id"]] = counts.get(row["company_id"], 0) + 1
  return counts


def deadline_urgency(row: dict[str, Any]) -> DeadlineUrgency:
  """`overdue` status (or a passed due date the cron has not swept yet) is overdue; within the ACTION_NEEDED window
  (or flagged so) is action_needed; everything else is upcoming."""
  days = deadlines.days_until_deadline(row["due_date"])
  if row["status"] == "overdue" or days < 0:
    return "overdue"
  if row["status"] == "action_needed" or days <= deadlines.ACTION_NEEDED_THRESHOLD_DAYS:
    return "action_needed"
  return "upcoming"


def _to_client_deadline(row: dict[str, Any]) -> dict[str, Any]:
  return {"title": row["title"], "dueDate": row["due_date"], "taxDeadlineType": row["tax_deadline_type"], "urgency": deadline_urgency(row)}


def pick_next_deadlines(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
  """Each company's next deadline (earliest due date; the first row seen wins a tie)."""
  earliest: dict[str, dict[str, Any]] = {}
  for row in rows:
    current = earliest.get(row["company_id"])
    if current is None or row["due_date"] < current["due_date"]:
      earliest[row["company_id"]] = row
  return {company_id: _to_client_deadline(row) for company_id, row in earliest.items()}


def sort_client_rows(rows: list[dict[str, Any]], compare_names: Callable[[str, str], int]) -> list[dict[str, Any]]:
  """Overdue deadlines first (earliest due date within the band), then unbooked count descending, then the name
  (`compare_names`: localeCompare(..., 'sv')) as the stable tie-break."""

  def compare(a: dict[str, Any], b: dict[str, Any]) -> int:
    a_overdue = (a["nextDeadline"] or {}).get("urgency") == "overdue"
    b_overdue = (b["nextDeadline"] or {}).get("urgency") == "overdue"
    if a_overdue != b_overdue:
      return -1 if a_overdue else 1
    if a_overdue and b_overdue:
      a_due, b_due = a["nextDeadline"]["dueDate"], b["nextDeadline"]["dueDate"]
      if a_due != b_due:
        return -1 if a_due < b_due else 1
    if a["unbookedCount"] != b["unbookedCount"]:
      return b["unbookedCount"] - a["unbookedCount"]
    return compare_names(a["name"], b["name"])

  return sorted(rows, key=functools.cmp_to_key(compare))


# Open deadlines kept per company on a portfolio row (earliest first).
DEADLINES_PER_COMPANY_CAP = 10


def group_deadlines_by_company(
  rows: Iterable[dict[str, Any]], compare_titles: Callable[[str, str], int], cap: int = DEADLINES_PER_COMPANY_CAP
) -> dict[str, list[dict[str, Any]]]:
  """Open deadlines per company, earliest due date first (the title breaks ties, `compare_titles`:
  localeCompare(..., 'sv')), capped per company. Input need not be sorted."""
  grouped: dict[str, list[dict[str, Any]]] = {}
  for row in rows:
    grouped.setdefault(row["company_id"], []).append(row)

  def compare(a: dict[str, Any], b: dict[str, Any]) -> int:
    if a["due_date"] != b["due_date"]:
      return -1 if a["due_date"] < b["due_date"] else 1
    return compare_titles(a["title"], b["title"])

  return {company_id: [_to_client_deadline(r) for r in sorted(group, key=functools.cmp_to_key(compare))[:cap]] for company_id, group in grouped.items()}


def filter_client_rows(rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
  """Case-insensitive free-text filter on name, the byrå's customer number and org number; digits also match the org number's digits, so
  "5560-1257" finds "5560125790"."""
  q = js_trim(query).lower()
  if not q:
    return rows
  q_digits = re.sub(r"[^0-9]", "", q)

  def matches(row: dict[str, Any]) -> bool:
    if q in row["name"].lower():
      return True
    if q in (row.get("clientNumber") or "").lower():
      return True
    org = row.get("orgNumber") or ""
    if q in org.lower():
      return True
    return len(q_digits) > 0 and q_digits in re.sub(r"[^0-9]", "", org)

  return [row for row in rows if matches(row)]
