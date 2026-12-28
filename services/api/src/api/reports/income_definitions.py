"""One definition of the statutory resultaträkning's revenue lines (port of src/lib/reports/income-definitions.ts).

Nettoomsättning per ÅRL (kostnadsslagsindelad RR, K2 and K3) is BAS 3000-3799; 38xx aktiverat arbete för egen räkning and
39xx övriga rörelseintäkter are lines of their own above rörelseresultatet. INK2R splits class 3 the same way (7410, 7412,
7413). Same accounts is not yet the same figure: the `basis` entry says which entries the income statement leaves out and how
it rounds. Account numbers are strings and compare lexicographically."""

from collections.abc import Sequence
from typing import NamedTuple


class AccountRange(NamedTuple):
  """An inclusive BAS range."""

  start: str
  end: str


NETTOOMSATTNING_RANGES: tuple[AccountRange, ...] = (AccountRange("3000", "3799"),)
AKTIVERAT_ARBETE_RANGES: tuple[AccountRange, ...] = (AccountRange("3800", "3899"),)
OVRIGA_RORELSEINTAKTER_RANGES: tuple[AccountRange, ...] = (AccountRange("3900", "3999"),)

# net_result's name on the page, the PDF and the xlsx: the figure leaves out every bokslut entry, so it is not the
# årsredovisning's "Årets resultat".
NET_RESULT_LABEL = "Resultat före bokslutstransaktioner"


def in_account_ranges(account: str, ranges: Sequence[AccountRange]) -> bool:
  return any(start <= account <= end for start, end in ranges)


# Returned next to the figures (income statement, MCP, v1), so a caller never guesses which accounts a number sums or which
# entries it leaves out. `basis` comes first because it qualifies every figure after it.
INCOME_STATEMENT_DEFINITIONS: dict[str, dict[str, str]] = {
  "basis": {
    "accounts": "3000-8989",
    "definition": (
      "Resultaträkning before bokslut, exact to the öre: every year-end entry (skatt, bokslutsdispositioner, year-end avskrivningar, "  # noqa: ISC002
      "kontantmetod cut-off) is excluded. Equals the årsredovisning and INK2R lines only while no bokslut entry is booked, and then only "  # noqa: ISC002
      "before their rounding to whole kronor; for a closed year's filed figures use gnubok_preview_arsredovisning."
    ),
  },
  "nettoomsattning": {
    "accounts": "3000-3799",
    "definition": (
      "Nettoomsättning: sales incl. egna uttag (34xx), fakturerade kostnader, sidointäkter, net of intäktskorrigeringar. Same accounts as "  # noqa: ISC002
      "the årsredovisning line and INK2R 3.1; see basis."
    ),
  },
  "aktiverat_arbete": {
    "accounts": "3800-3899",
    "definition": "Aktiverat arbete för egen räkning. Own work capitalised as an asset; not part of nettoomsättning.",
  },
  "ovriga_rorelseintakter": {
    "accounts": "3900-3999",
    "definition": ("Övriga rörelseintäkter (e.g. gains on sold assets, grants, exchange gains on operating items). Not part of nettoomsättning."),
  },
  "total_revenue": {
    "accounts": "3000-3999",
    "definition": (
      "All class 3 operating income: nettoomsättning + aktiverat arbete + övriga rörelseintäkter. Not the statutory revenue figure; use "  # noqa: ISC002
      "nettoomsattning for \"revenue\"."
    ),
  },
  "total_expenses": {
    "accounts": "4000-7999",
    "definition": ("Operating expenses (class 4-7), including avskrivningar and övriga rörelsekostnader booked outside bokslut; see basis."),
  },
  "rorelseresultat": {
    "accounts": "3000-7999",
    "definition": "Rörelseresultat before bokslut entries: operating income minus operating expenses, before finansiella poster.",
  },
  "total_financial": {
    "accounts": "8000-8989",
    "definition": (
      "Class 8 except årets resultat (8990-8999): finansiella poster, plus any bokslutsdispositioner (88xx) or skatt (89xx) booked outside bokslut; see basis."
    ),
  },
  "net_result": {
    "accounts": "3000-8989",
    "definition": f"{NET_RESULT_LABEL}: rorelseresultat + total_financial. Not årets resultat once bokslut entries are booked; see basis.",
  },
}
