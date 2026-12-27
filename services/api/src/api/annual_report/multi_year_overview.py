"""The flerårsöversikt of the förvaltningsberättelse and the equity posts at year end
(src/lib/bokslut/arsredovisning/build-data.ts)."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple

from api.annual_report.ixbrl.k2_mapper import ConceptAmounts, K2MappingResult, YearField, map_trial_balances_to_k2
from api.annual_report.repository import FiscalYear
from api.annual_report.trial_balance import TrialBalancePair
from api.annual_report.types import EgenKapitalRow, FlerarsoversiktRow
from api.closing.latent_tax import LATENT_TAX_DEFAULT_RATE
from api.money import from_double, js_math_round, to_double

_ZERO = Decimal(0)


def post_amount(amounts: ConceptAmounts, concept: str, year: YearField = "current") -> Decimal:
  """The post's amount for the year, 0 when the statement does not carry it."""
  return (post.of(year) if (post := amounts.get(concept)) else None) or _ZERO


def calculate_soliditet(mapping: K2MappingResult) -> Decimal | None:
  """K2 defines soliditet as adjusted equity divided by total assets, in percent with one decimal. Adjusted equity includes the
  equity portion of obeskattade reserver although they stay a balance sheet section of their own. None without assets."""
  totals = mapping.totals
  if totals.tillgangar.current <= 0:
    return None
  adjusted_equity = to_double(totals.eget_kapital.current) + to_double(totals.obeskattade_reserver.current) * (1 - LATENT_TAX_DEFAULT_RATE)
  return from_double(js_math_round(adjusted_equity / to_double(totals.tillgangar.current) * 1000) / 10)


def _overview_row(year: FiscalYear, mapping: K2MappingResult) -> FlerarsoversiktRow:
  return {
    "year": year.name,
    "net_revenue": post_amount(mapping.rr, "Nettoomsattning"),
    "result_after_financial": mapping.totals.resultat_efter_finansiella_poster.current,
    "soliditet_pct": calculate_soliditet(mapping),
  }


def build_flerarsoversikt(
  years: Sequence[FiscalYear], mapping: K2MappingResult, comparison_id: str | None, tb_pairs: Mapping[str, TrialBalancePair | None]
) -> list[FlerarsoversiktRow]:
  """The rows of `years`, oldest first, the last one the year of the report (`mapping`).

  An earlier year is mapped from its own trial balances, with the same equity table (an ekonomisk förening's soliditet is read
  from medlemsinsatser and förlagsinsatser every year) and, when it was never closed in these books, with its result derived as
  in the balance sheet's comparison column. The comparison year's revenue and result are the resultaträkning's own comparison
  column, so the table ties to it by construction. A year whose trial balance is unavailable (`None`, a partial SIE import)
  shows zeros rather than blocking the document."""
  rows: list[FlerarsoversiktRow] = []
  for year in years[:-1]:
    if (pair := tb_pairs.get(year.id)) is None:
      rows.append({"year": year.name, "net_revenue": _ZERO, "result_after_financial": _ZERO, "soliditet_pct": None})
      continue
    row = _overview_row(year, map_trial_balances_to_k2(pair, None, current_is_prior_year=True, legal_form=mapping.legal_form))
    if year.id == comparison_id:
      row["net_revenue"] = post_amount(mapping.rr, "Nettoomsattning", "previous")
      row["result_after_financial"] = mapping.totals.resultat_efter_finansiella_poster.previous or _ZERO
    rows.append(row)
  return [*rows, _overview_row(years[-1], mapping)]


class _EquityPost(NamedTuple):
  label: str
  concept: str
  # Printed at 0 kr too.
  always_show: bool = False


_EQUITY_POSTS = {
  "aktiebolag": (
    _EquityPost("Aktiekapital", "Aktiekapital", always_show=True),
    _EquityPost("Ej registrerat aktiekapital", "EjRegistreratAktiekapital"),
    _EquityPost("Bunden överkursfond", "OverkursfondBunden"),
    _EquityPost("Uppskrivningsfond", "Uppskrivningsfond"),
    _EquityPost("Reservfond", "Reservfond"),
    _EquityPost("Överkursfond", "Overkursfond"),
    _EquityPost("Balanserat resultat", "BalanseratResultat", always_show=True),
    _EquityPost("Årets resultat", "AretsResultatEgetKapital", always_show=True),
  ),
  # ÅRL 3 kap. 10 b §: insatser as their own posts, no share capital.
  "ekonomisk_forening": (
    _EquityPost("Medlemsinsatser", "Medlemsinsatser", always_show=True),
    _EquityPost("Förlagsinsatser", "Forlagsinsatser"),
    _EquityPost("Uppskrivningsfond", "Uppskrivningsfond"),
    _EquityPost("Reservfond", "Reservfond"),
    _EquityPost("Balanserat resultat", "BalanseratResultat", always_show=True),
    _EquityPost("Årets resultat", "AretsResultatEgetKapital", always_show=True),
  ),
}


def build_equity_changes(mapping: K2MappingResult) -> list[EgenKapitalRow]:
  """The equity posts (20xx) at year end, never obeskattade reserver: those are not eget kapital."""
  rows: list[EgenKapitalRow] = [
    {"label": post.label, "amount": held}
    for post in _EQUITY_POSTS[mapping.legal_form]
    if (held := post_amount(mapping.br, post.concept)) != 0 or post.always_show
  ]
  return [*rows, {"label": "Summa eget kapital", "amount": mapping.totals.eget_kapital.current}]
