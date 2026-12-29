"""The inkomstår the owner filings and Ägarskatt open on (port of src/lib/bolaget/capital/filing-year.ts)."""

from api.corporate.owner_tax.k10_parameters import supported_k10_years


def income_year_to_file(today: str) -> int:
  """The inkomstår whose owner filings are due: last year in January, while KU31 (dividends) and KU20 (interest to
  owners) for it are due by 31 January; this year from February. One rule for the pages that work per inkomstår:
  Kapitalhändelser opens KU31 on it, Ägarskatt och närstående opens on it. `today` is the Stockholm date."""
  year = int(today[:4])
  return year - 1 if today[5:7] == "01" else year


def owner_tax_opening_year(today: str) -> int:
  """The inkomstår Ägarskatt och närstående opens on: the year to file, unless it has no K10 underlag yet (its
  inkomstbasbelopp and statslåneränta are not here) while an earlier year has one: then the latest such year."""
  year = income_year_to_file(today)
  supported = supported_k10_years()
  if year in supported:
    return year
  return max((y for y in supported if y < year), default=year)
