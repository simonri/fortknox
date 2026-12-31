"""The autonomy ladder (port of src/lib/arkiv/lint/autonomy.ts). A document type earns a lower audit rate per company by
having its audited records confirmed unchanged; a person changing an audited field pulls the type back down. Levels are
recomputed nightly from the review activities of the last 90 days."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from api.common.js_error import truthy

AUDIT_WINDOW_DAYS = 90

MIN_AUDITED = 10
"""Audits needed before a type can leave level 0."""

AUDIT_ONE_IN_BY_LEVEL = {0: 20, 1: 40, 2: 80, 3: 160}
"""One settled record in this many goes to a person at each level."""


@dataclass(slots=True)
class AuditTally:
  audited: int = 0
  changed: int = 0


def autonomy_level(tally: AuditTally) -> int:
  if tally.audited < MIN_AUDITED:
    return 0
  rate = tally.changed / tally.audited
  if rate <= 0.02:
    return 3
  if rate <= 0.05:
    return 2
  if rate <= 0.1:
    return 1
  return 0


def audit_one_in(level: int | None) -> int:
  """The audit rate of a level; level 0's for no level and an unknown one."""
  return AUDIT_ONE_IN_BY_LEVEL.get(level or 0, AUDIT_ONE_IN_BY_LEVEL[0])


def tally_audits(activities: Iterable[Mapping[str, Any]]) -> dict[str, AuditTally]:
  """Review activities (`{schema_type, detail}`) per schema type: an audit is a review whose detail carries `audit`."""
  tallies: dict[str, AuditTally] = {}
  for activity in activities:
    schema_type, detail = activity["schema_type"], activity["detail"]
    audit = detail.get("audit") if isinstance(detail, dict) else None
    if not schema_type or not truthy(audit):
      continue
    tally = tallies.setdefault(schema_type, AuditTally())
    tally.audited += 1
    if isinstance(audit, dict) and truthy(audit.get("changed")):
      tally.changed += 1
  return tallies
