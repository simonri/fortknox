"""The BAS ranges of the statutory resultaträkning's revenue lines (src/lib/reports/income-definitions.ts, value stub until
reports.api.05): nettoomsättning per ÅRL is 3000-3799, 38xx aktiverat arbete för egen räkning and 39xx övriga
rörelseintäkter are lines of their own. The K2 mapper and the income statement read the ranges from here."""

from typing import NamedTuple


class AccountRange(NamedTuple):
  """An inclusive BAS range. Account numbers are strings and compare lexicographically."""

  start: str
  end: str


NETTOOMSATTNING_RANGES: tuple[AccountRange, ...] = (AccountRange("3000", "3799"),)
AKTIVERAT_ARBETE_RANGES: tuple[AccountRange, ...] = (AccountRange("3800", "3899"),)
OVRIGA_RORELSEINTAKTER_RANGES: tuple[AccountRange, ...] = (AccountRange("3900", "3999"),)
