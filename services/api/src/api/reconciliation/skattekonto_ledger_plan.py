"""Which open Skatteverket rows does which open verifikat on 1630 hold, exactly to the öre (port of
src/lib/reconciliation/skattekonto-ledger-plan.ts, ported early by reconciliation.delta.03)? The link plan behind the
skattekonto reconciliation's ledger proposals: a previous system often books a month's skattekonto as one verifikat.

Arithmetic only, in two steps.

1. Segments. Walk the open rows and verifikat in date order and keep the running gap (verifikat minus rows, in öre)
   after each date. When the gap returns to a value it had at an earlier date, everything still unassigned in between
   sums to zero: that segment closes and is taken out, so a pair that spans an inner one still closes around it.
2. Within a segment, verifikat that cancel each other exactly are set aside. One left holds every row; several split
   the rows in date order at the only change of date where each cut fits.

A run is proposed only when no part of its rows nets to zero. Anything that is a choice rather than arithmetic is left
to a manual match. Each proposal is an exact N:1 link.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.money import round_ore

MAX_PLAN_ROWS_PER_ENTRY = 50
"""The N:1 link's own cap (link_skattekonto_rows, match_pairs)."""

MAX_SUBSET_SUMS = 100_000
"""Subset sums kept while looking for a part that nets to zero; past it the run is not proposed."""


@dataclass(frozen=True)
class LedgerPlanItem:
  """LedgerPlanRow (amount in Skatteverket sign; not linkable: a dead link) or LedgerPlanEntry (what no row explains of
  the verifikat on 1630, ledger sign; not linkable: a verifikat a link refuses)."""

  id: str
  date: str
  amount: Decimal
  linkable: bool = True


@dataclass(frozen=True)
class PlannedLedgerLink:
  journal_entry_id: str
  # The rows the verifikat holds, in date order.
  event_ids: list[str]
  # Their sum, Skatteverket sign: equal to the verifikat's open amount.
  total: Decimal
  # The earliest and latest date among the rows and the verifikat.
  from_date: str
  to_date: str


@dataclass(frozen=True)
class _Item:
  kind: Literal["row", "entry"]
  id: str
  date: str
  ore: int
  linkable: bool


def to_ore(amount: Decimal) -> int:
  """Math.round(amount * 100): half up toward +Infinity, as JS rounds (the amounts are öre-rounded already)."""
  return int((amount * 100 + Decimal("0.5")).to_integral_value(rounding="ROUND_FLOOR"))


def _by_date_then_id(item: _Item) -> tuple[str, str]:
  return item.date, item.id


def _has_zero_sum_part(ores: list[int]) -> bool | None:
  """Whether a part of the amounts sums to zero (the whole run sums to its verifikat, never zero). None when the search
  grew past MAX_SUBSET_SUMS: unknown."""
  sums: set[int] = set()
  for value in ores:
    if value == 0:
      return True
    found = {value, *(s + value for s in sums)}
    if 0 in found:
      return True
    sums |= found
    if len(sums) > MAX_SUBSET_SUMS:
      return None
  return False


def _without_cancelling(entries: list[_Item]) -> list[_Item] | None:
  """The verifikat without those that cancel each other; None when they do not pair up evenly (which of two equal
  verifikat is the real one is a choice)."""
  by_ore: dict[int, list[_Item]] = {}
  for e in entries:
    by_ore.setdefault(e.ore, []).append(e)
  kept: list[_Item] = []
  for value, group in by_ore.items():
    opposite = by_ore.get(-value)
    if not opposite:
      kept.extend(group)
    elif len(opposite) != len(group):
      return None
  return sorted(kept, key=_by_date_then_id)


def _link(entry: _Item, rows: list[_Item]) -> PlannedLedgerLink:
  dates = [entry.date, *(r.date for r in rows)]
  return PlannedLedgerLink(entry.id, [r.id for r in rows], round_ore(Decimal(sum(r.ore for r in rows)) / 100), min(dates), max(dates))


def _links_of(segment: list[_Item]) -> list[PlannedLedgerLink]:
  """The links one closed segment proposes; empty when arithmetic alone cannot split it."""
  rows = [i for i in segment if i.kind == "row"]
  if not rows or any(not r.linkable for r in rows):
    return []
  entries = _without_cancelling([i for i in segment if i.kind == "entry"])
  if not entries or any(not e.linkable for e in entries):
    return []
  if len({e.date for e in entries}) != len(entries):
    return []

  # The running sum of the rows at every change of date: (rows taken so far, sum).
  cuts: list[tuple[int, int]] = []
  total = 0
  for i, row in enumerate(rows):
    total += row.ore
    if i == len(rows) - 1 or rows[i + 1].date != row.date:
      cuts.append((i + 1, total))
  links: list[PlannedLedgerLink] = []
  start = 0
  target = 0
  for j, entry in enumerate(entries):
    target += entry.ore
    fits = [cuts[-1]] if j == len(entries) - 1 else [c for c in cuts if c[1] == target]
    if len(fits) != 1 or fits[0][1] != target or fits[0][0] <= start:
      return []
    run = rows[start : fits[0][0]]
    if len(run) > MAX_PLAN_ROWS_PER_ENTRY or _has_zero_sum_part([r.ore for r in run]) is not False:
      return []
    links.append(_link(entry, run))
    start = fits[0][0]
  return links


def plan_skattekonto_ledger_links(rows: list[LedgerPlanItem], entries: list[LedgerPlanItem]) -> list[PlannedLedgerLink]:
  """planSkattekontoLedgerLinks."""
  items = [_Item("row", r.id, r.date, to_ore(r.amount), r.linkable) for r in rows]
  items += [_Item("entry", e.id, e.date, to_ore(e.amount), e.linkable) for e in entries]
  # A zero amount moves nothing and settles nothing.
  items = sorted((i for i in items if i.ore != 0), key=_by_date_then_id)

  planned: list[PlannedLedgerLink] = []
  # Unassigned items in date order, and for each gap value the length of `pending` at the latest date it was seen.
  pending: list[_Item] = []
  marks: dict[int, int] = {0: 0}
  gap = 0
  i = 0
  while i < len(items):
    on = items[i].date
    while i < len(items) and items[i].date == on:
      pending.append(items[i])
      gap += items[i].ore if items[i].kind == "entry" else -items[i].ore
      i += 1
    start = marks.get(gap)
    if start is None:
      marks[gap] = len(pending)
      continue
    # Closed whether or not it is proposed: an exact segment that cannot be split stays out of every larger one.
    planned.extend(_links_of(pending[start:]))
    del pending[start:]
    marks = {value: position for value, position in marks.items() if position <= start}
  return planned
