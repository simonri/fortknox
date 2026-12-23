"""src/lib/measures/explain.ts (reports.api.11): tiesOut and pageOf, ported ahead for the unexplained checks; the rest is reports'."""

from collections.abc import Sequence

from api.money import Number, round_ore, to_double


def ties_out(total: Number, value: Number, addends: int) -> bool:
  """tiesOut: a breakdown's sum equals the figure. Each rounded addend may be off by half an öre, so the tolerance
  grows with the number of addends."""
  return abs(to_double(round_ore(total)) - to_double(value)) <= 0.005 * max(1, addends) + 1e-9


def page_of[T](items: Sequence[T], *, limit: int, offset: int) -> tuple[list[T], int, int | None]:
  """pageOf: the page's items, the total, and the next page's offset (None on the last page)."""
  page = list(items[offset : offset + limit])
  next_offset = offset + len(page)
  return page, len(items), next_offset if next_offset < len(items) else None
