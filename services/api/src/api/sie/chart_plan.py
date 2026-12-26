"""What an SIE import does to the company's chart of accounts (port of src/lib/import/chart-plan.ts). The insert itself is
account-sync.ts's (syncMappedAccounts)."""

from collections.abc import Mapping, Sequence, Set
from typing import Any, Final

from api.common.zod import js_trim

# How many accounts the preview's chart card shows by number.
CHART_SAMPLE_SIZE: Final = 8


def plan_chart_changes(mappings: Sequence[Mapping[str, Any]], existing_numbers: Set[str]) -> dict[str, Any]:
  """The distinct target accounts missing from the chart, and those already there: `{toCreate, existing, sample}`.

  An unmapped source is in neither count: the import refuses to run until it is mapped. Two sources remapped onto one
  target count once. The sample carries the name the import gives the account: the file's own for an identity mapping,
  else that of the account it was mapped to."""
  seen: set[str] = set()
  to_create: list[dict[str, str]] = []
  existing = 0
  for mapping in mappings:
    number = mapping["targetAccount"]
    if not number or number in seen:
      continue
    seen.add(number)
    if number in existing_numbers:
      existing += 1
      continue
    file_name = js_trim(mapping.get("sourceName") or "")
    own = file_name if mapping["sourceAccount"] == number else ""
    to_create.append({"number": number, "name": own or mapping.get("targetName") or file_name})
  to_create.sort(key=lambda account: account["number"])
  return {"toCreate": len(to_create), "existing": existing, "sample": to_create[:CHART_SAMPLE_SIZE]}
