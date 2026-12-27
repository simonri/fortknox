"""The skattekonto rows as the page shows them (extensions/general/skatteverket/lib/skattekonto-buckets.ts)."""

from collections.abc import Iterable, Mapping
from typing import Any

from api.common.dates import is_past_due


def split_transactions(rows: Iterable[Mapping[str, Any]], today: str) -> dict[str, list[Mapping[str, Any]]]:
  """{booked, overdue, upcoming, ignored}, each in the rows' order. Skatteverket's kommande rows include charges whose due date has
  passed: those are `overdue`. An ignored row leaves the work buckets whatever its status, and is still counted."""
  buckets: dict[str, list[Mapping[str, Any]]] = {"booked": [], "overdue": [], "upcoming": [], "ignored": []}
  for row in rows:
    if row["is_ignored"]:
      bucket = "ignored"
    elif row["status"] == "booked":
      bucket = "booked"
    else:
      due = row["forfallodatum"] if row["forfallodatum"] is not None else row["transaktionsdatum"]
      bucket = "overdue" if is_past_due(due, today) else "upcoming"
    buckets[bucket].append(row)
  return buckets
