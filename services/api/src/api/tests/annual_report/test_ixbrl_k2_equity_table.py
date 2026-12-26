"""Förändringar i eget kapital in the K2 iXBRL document (src/lib/bokslut/ixbrl/__tests__/k2-equity-table.test.ts): one column per equity
post, one row per kind of movement, every figure tagged. The chain is the real one, from the year's verifikat through the report's
specification and the document input to the table.

The first year is Bolagsverket's test criteria for the table (Testunderlag för K2-årsredovisning, taxonomy 2024-09-12): a dividend with the
rest of the result carried forward, a received aktieägartillskott, and a fondemission that takes the bunden överkursfond. The other years are
what the criteria leave out: the fri överkursfond, a result that ends on 50 öre, the uppskrivningsfond, and movements the taxonomy has no
concept for."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import count
from typing import Any

import pytest
from api.annual_report.equity_specification import EquityEntry, EquityEntryLine, EquityYearInput, build_equity_specification, k2_equity_posts
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.ixbrl.k3_adapters import k3_equity_from_specification
from api.annual_report.trial_balance import TrialBalancePair
from api.money import Number
from api.tests.annual_report.ixbrl_inputs import Input, amount, assert_well_formed, facts_of, generate, make_input, numeric_facts
from api.tests.annual_report.trial_balance_years import tb_row

# ---- two years of books ----

# An equity account's balance per account number, credit-positive (a loss on 2099 is negative).
type Balances = Mapping[str, Number]


@dataclass(frozen=True)
class Books:
  """The equity accounts at the start and end of 2024 and at the end of 2025, each year's equity verifikat, and what the company owns
  besides the bank."""

  opening_2024: Balances
  closing_2024: Balances
  entries_2024: Sequence[EquityEntry]
  closing_2025: Balances
  entries_2025: Sequence[EquityEntry]
  assets_2025: Balances | None = None


# The bank balance of every year here: more than any year's equity.
BANK = 1_000_000


def _sides(balance: Number) -> tuple[Number, Number]:
  """A credit-positive balance as (debit, credit)."""
  return max(-balance, 0), max(balance, 0)


def _trial_balances(closing: Balances, assets: Balances) -> TrialBalancePair:
  """A year's trial balance after and before its closing entry: the equity accounts, the bank, a debt that balances them, and the year's
  result on one result account (sales in a profit year, rent in a loss year)."""
  result = closing.get("2099", 0)
  owned = [tb_row(account, each, 0) for account, each in assets.items()]
  debt = BANK + sum(assets.values()) - sum(closing.values())
  balances = [tb_row("1930", BANK, 0), *owned, tb_row("2350", 0, debt)]
  equity = [tb_row(account, *_sides(each)) for account, each in closing.items()]
  account = "5010" if result < 0 else "3010"
  return TrialBalancePair(
    full=[*balances, *equity, tb_row(account, abs(result), abs(result))],
    pre_closing=[*balances, *(row for row in equity if row["account_number"] != "2099"), tb_row(account, *_sides(result))],
  )


def _equity_rows(opening: Balances, closing: Balances) -> list[dict[str, Any]]:
  """The equity accounts as the year's full trial balance holds them: opening and closing."""
  rows = []
  for account in sorted({*opening, *closing}):
    (opening_debit, opening_credit), (closing_debit, closing_credit) = (_sides(year.get(account, 0)) for year in (opening, closing))
    rows.append(
      {
        "account_number": account,
        "opening_debit": opening_debit,
        "opening_credit": opening_credit,
        "closing_debit": closing_debit,
        "closing_credit": closing_credit,
      }
    )
  return rows


_numbers = count(1)


def _entry(*lines: tuple[str, Number, Number], description: str | None = None, source_type: str = "manual", entry_date: str = "2025-05-15") -> EquityEntry:
  number = next(_numbers)
  return EquityEntry(f"je-{number}", f"A{number}", entry_date, description, source_type, None, [EquityEntryLine(*line) for line in lines])


def _closing_entry(year: str, result: Number) -> EquityEntry:
  """The result accounts against 2099."""
  debit, credit = _sides(result)
  return _entry(("8999", credit, debit), ("2099", debit, credit), source_type="year_end", entry_date=f"{year}-12-31")


def _year(name: str, opening: Balances, closing: Balances, entries: Sequence[EquityEntry]) -> EquityYearInput:
  return EquityYearInput(f"fp-{name}", name, f"{name}-01-01", f"{name}-12-31", _equity_rows(opening, closing), entries)


def _build_input(books: Books) -> tuple[Input, list[str]]:
  """The document input of the books, built as the report builds it, and the specification's warnings: the balance sheet from the trial
  balances, the specification from the verifikat tied to that balance sheet, and the rest of the förvaltningsberättelse repeating the same
  figures (the same fact in two places is one value)."""
  mapping = map_trial_balances_to_k2(_trial_balances(books.closing_2025, books.assets_2025 or {}), _trial_balances(books.closing_2024, {}))
  specification = build_equity_specification(
    posts=k2_equity_posts("aktiebolag"),
    current=_year("2025", books.closing_2024, books.closing_2025, books.entries_2025),
    previous=_year("2024", books.opening_2024, books.closing_2024, books.entries_2024),
    balance_sheet=mapping,
    row_labels="k2",
  )
  assert specification["integrity_issues"] == []

  ixbrl = make_input() | {"rr": mapping.rr, "br": mapping.br, "totals": mapping.totals}
  fb = ixbrl["forvaltningsberattelse"]
  # As build_ixbrl_input passes it: the K2 row labels, the year only.
  fb["eget_kapital_specifikation"] = {**k3_equity_from_specification(specification, mapping.br, "k2"), "previous": None}
  revenue, result = mapping.rr["Nettoomsattning"], mapping.totals.resultat_efter_finansiella_poster
  fb["flerarsoversikt"] = [
    {"year": year, "nettoomsattning": sales, "resultat_efter_finansiella_poster": earned, "soliditet_pct": soliditet}
    for year, sales, earned, soliditet in (("2025", revenue.current, result.current, 30), ("2024", revenue.previous, result.previous, 20))
  ]
  fb["flerars_perioder"] = fb["flerars_perioder"][:2]
  free = {
    key: mapping.br[concept].current
    for key, concept in (("balanserat_resultat", "BalanseratResultat"), ("overkursfond", "Overkursfond"), ("arets_resultat", "AretsResultatEgetKapital"))
  }
  fb["resultatdisposition"] = {
    **free,
    "summa": sum(free.values()),
    "utdelning": 0,
    "balanseras_i_ny_rakning": sum(free.values()),
    "kommentar": "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
  }
  return ixbrl, specification["warnings"]


# ---- reading the document ----


def _facts(part: str, name: str) -> dict[str, Decimal]:
  """Every tagged fact of a concept, context to value."""
  return {fact.context: fact.value for fact in numeric_facts(part) if fact.name == name}


def _movement(table: str, name: str) -> dict[str, Decimal]:
  """The facts of a ForandringEgetKapital... concept."""
  return _facts(table, f"ForandringEgetKapital{name}")


def _conflicting_facts(xhtml: str) -> dict[tuple[str, str], set[Decimal]]:
  """Facts with the same concept and context but another value (TA 2.7.1: there must be none)."""
  values: dict[tuple[str, str], set[Decimal]] = {}
  for fact in numeric_facts(xhtml):
    values.setdefault((fact.name, fact.context), set()).add(fact.value)
  assert values
  return {key: each for key, each in values.items() if len(each) > 1}


def _shown_as_decrease(table: str, name: str) -> bool:
  """A presentational minus sits right before the fact: the figure reduces equity."""
  return facts_of(table, f"ForandringEgetKapital{name}", "period0")[0].minus_shown


def _equity_table(xhtml: str) -> str:
  start = xhtml.index("<th>Förändringar i eget kapital</th>")
  return xhtml[start : xhtml.index("</table>", start)]


def _printed_rows(table: str) -> list[tuple[str, list[int | None]]]:
  """The table's rows under its heading as a reader sees them: the label and each cell's figure, a blank cell as None."""
  rows = []
  for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.DOTALL):
    label = re.search(r"<th>([^<]*)</th>", row)
    texts = [re.sub(r"<[^>]+>|\s", "", cell) for cell in re.findall(r'<td class="num">(.*?)</td>', row, re.DOTALL)]
    rows.append((label[1] if label else "", [int(text.replace("−", "-")) if text else None for text in texts]))
  return rows


def _printed_row(table: str, label: str) -> list[int | None]:
  return next(cells for each, cells in _printed_rows(table) if each == label)


def _assert_adds_up(table: str) -> None:
  """Each column, as printed: the opening and every row down to the closing."""
  opening, *movements, closing = (cells for _, cells in [row for row in _printed_rows(table) if row[1]])
  assert opening == _printed_row(table, "Belopp vid årets ingång")
  assert closing == _printed_row(table, "Belopp vid årets utgång")
  assert movements
  assert [sum(cell or 0 for cell in column) for column in zip(opening, *movements, strict=True)] == closing


@dataclass(frozen=True)
class Document:
  ixbrl: Input
  specification_warnings: list[str]
  xhtml: str
  # The document's warnings about this table.
  warnings: list[str]

  @property
  def table(self) -> str:
    return _equity_table(self.xhtml)


def _document(ixbrl: Input, specification_warnings: Sequence[str] = ()) -> Document:
  generated = generate(ixbrl)
  warnings = [warning for warning in generated["warnings"] if warning.startswith("Förändringar i eget kapital")]
  return Document(ixbrl, list(specification_warnings), generated["xhtml"], warnings)


def _untagged(*cells: str) -> list[str]:
  return [f"Förändringar i eget kapital: {', '.join(cells)} har inget eget begrepp i taxonomin och lämnas otaggade: granska raderna innan inlämning."]


# ---- the test criteria ----

# 2024 closed with aktiekapital 25 000, bunden överkursfond 100 000, balanserat resultat 60 000 and a result of 40 000. In 2025 the stämma
# pays 10 000 of that result as dividend and carries 30 000 forward; the owner gives an unconditional tillskott of 40 000; a fondemission moves
# the bunden överkursfond into the aktiekapital; the year's result is 120 000.
CRITERIA_YEAR = Books(
  opening_2024={"2081": 25_000, "2087": 100_000, "2091": 60_000},
  closing_2024={"2081": 25_000, "2087": 100_000, "2091": 60_000, "2099": 40_000},
  entries_2024=[_closing_entry("2024", 40_000)],
  closing_2025={"2081": 125_000, "2091": 90_000, "2093": 40_000, "2099": 120_000},
  entries_2025=[
    _entry(("2099", 40_000, 0), ("2898", 0, 10_000), ("2091", 0, 30_000), description="Årsstämmans disposition"),
    _entry(("1930", 40_000, 0), ("2093", 0, 40_000), description="Aktieägartillskott"),
    _entry(("2087", 100_000, 0), ("2081", 0, 100_000), description="Fondemission"),
    _closing_entry("2025", 120_000),
  ],
)


class TestForandringarPerPost:
  @pytest.fixture
  def document(self) -> Document:
    return _document(*_build_input(CRITERIA_YEAR))

  def test_is_well_formed_and_leaves_nothing_untagged(self, document: Document) -> None:
    assert_well_formed(document.xhtml)
    assert document.specification_warnings == []
    assert document.warnings == []
    # Every cell that holds a figure holds a fact.
    figures = [cell for _, cells in _printed_rows(document.table) for cell in cells if cell is not None]
    assert len(figures) > 20
    assert len(numeric_facts(document.table)) == len(figures)

  def test_has_one_column_per_post_that_holds_anything_and_the_k2_taxonomys_row_labels(self, document: Document) -> None:
    assert re.findall(r"<th[^>]*>([^<]*)</th>", document.table) == [
      "Förändringar i eget kapital",
      "Aktiekapital",
      "Bunden överkursfond",
      "Balanserat resultat",
      "Årets resultat",
      "Totalt",
      "Belopp vid årets ingång",
      "Balanseras i ny räkning",
      "Vinstutdelning",
      "Erhållna aktieägartillskott",
      "Fondemission",
      "Årets resultat",
      "Belopp vid årets utgång",
    ]

  def test_opens_and_closes_each_post_with_the_balance_sheets_own_figures(self, document: Document) -> None:
    table = document.table
    assert _facts(table, "Aktiekapital") == {"balans1": 25_000, "balans0": 125_000}
    assert _facts(table, "OverkursfondBunden") == {"balans1": 100_000, "balans0": 0}
    assert _facts(table, "BalanseratResultat") == {"balans1": 60_000, "balans0": 130_000}
    assert _facts(table, "AretsResultatEgetKapital") == {"balans1": 40_000, "balans0": 120_000}
    assert _facts(table, "EgetKapital") == {"balans1": 225_000, "balans0": 375_000}
    assert document.ixbrl["br"]["Aktiekapital"] == amount(125_000, 25_000)
    assert document.ixbrl["br"]["BalanseratResultat"] == amount(130_000, 60_000)

  def test_repeats_no_fact_with_another_value(self, document: Document) -> None:
    """TA 2.7.1. The balance sheet, the table and the resultatdisposition tag the same balance."""
    assert len(facts_of(document.xhtml, "BalanseratResultat", "balans0")) == 3
    assert len(facts_of(document.xhtml, "EgetKapital", "balans1")) == 2
    assert _conflicting_facts(document.xhtml) == {}

  def test_tags_a_dividend_and_the_rest_carried_forward(self, document: Document) -> None:
    """Criterion: utdelning och balansering."""
    table = document.table
    # "Minskning av periodens resultat vid utdelning": a positive fact, shown with a minus.
    for name in ("AretsResultatUtdelning", "TotaltUtdelning"):
      assert _movement(table, name) == {"period0": 10_000}
      assert _shown_as_decrease(table, name)
    # "Ökning (minskning) ... vid balansering i ny räkning": signed.
    assert _movement(table, "BalanseratResultatBalanserasNyRakning") == {"period0": 30_000}
    assert _movement(table, "AretsResultatBalanserasNyRakning") == {"period0": -30_000}
    assert _movement(table, "TotaltBalanserasNyRakning") == {"period0": 0}

  def test_tags_a_received_aktieagartillskott(self, document: Document) -> None:
    assert _movement(document.table, "BalanseratResultatErhallnaAktieagartillskott") == {"period0": 40_000}
    assert _movement(document.table, "TotaltErhallnaAktieagartillskott") == {"period0": 40_000}

  def test_tags_a_fondemission_that_takes_the_bunden_overkursfond(self, document: Document) -> None:
    table = document.table
    assert _movement(table, "AktiekapitalFondemission") == {"period0": 100_000}
    # "Minskning av bunden överkursfond vid fondemission": a positive fact, shown with a minus.
    assert _movement(table, "BundenOverkursfondFondemission") == {"period0": 100_000}
    assert _shown_as_decrease(table, "BundenOverkursfondFondemission")
    assert _movement(table, "TotaltFondemission") == {"period0": 0}

  def test_tags_the_years_result(self, document: Document) -> None:
    assert _movement(document.table, "AretsResultatAretsResultat") == {"period0": 120_000}
    assert _movement(document.table, "TotaltAretsResultat") == {"period0": 120_000}

  def test_adds_up_as_printed(self, document: Document) -> None:
    # Aktiekapital, Bunden överkursfond, Balanserat resultat, Årets resultat, Totalt.
    assert _printed_row(document.table, "Belopp vid årets ingång") == [25_000, 100_000, 60_000, 40_000, 225_000]
    assert _printed_row(document.table, "Vinstutdelning") == [None, None, None, -10_000, -10_000]
    assert _printed_row(document.table, "Fondemission") == [100_000, -100_000, None, None, 0]
    assert _printed_row(document.table, "Belopp vid årets utgång") == [125_000, 0, 130_000, 120_000, 375_000]
    _assert_adds_up(document.table)


# ---- what the criteria leave out ----


class TestTheFriOverkursfond:
  """2024 closed with a loss of 30 000. In 2025 the stämma covers it from the fri överkursfond and pays 20 000 of the fund as dividend,
  20 000 of an earlier tillskott is repaid, and a nyemission brings 10 000 in aktiekapital and 90 000 over par to the fund."""

  @pytest.fixture
  def document(self) -> Document:
    books = Books(
      opening_2024={"2081": 25_000, "2093": 50_000, "2097": 200_000},
      closing_2024={"2081": 25_000, "2093": 50_000, "2097": 200_000, "2099": -30_000},
      entries_2024=[_closing_entry("2024", -30_000)],
      closing_2025={"2081": 35_000, "2093": 30_000, "2097": 240_000, "2099": 10_000},
      entries_2025=[
        _entry(("2097", 30_000, 0), ("2099", 0, 30_000), description="Förlusten täcks av överkursfonden"),
        _entry(("2097", 20_000, 0), ("2898", 0, 20_000), description="Utdelning"),
        _entry(("2093", 20_000, 0), ("1930", 0, 20_000), description="Återbetalt aktieägartillskott"),
        _entry(("1930", 100_000, 0), ("2081", 0, 10_000), ("2097", 0, 90_000), description="Nyemission"),
        _closing_entry("2025", 10_000),
      ],
    )
    return _document(*_build_input(books))

  def test_tags_every_movement_of_the_fund(self, document: Document) -> None:
    table = document.table
    assert document.specification_warnings == []
    assert document.warnings == []
    # "Minskning av fri överkursfond vid balansering i ny räkning", "... vid utdelning" and "Minskning av balanserat resultat vid
    # återbetalning av aktieägartillskott": a decrease is a positive fact shown with a minus.
    for name, value in (
      ("OverkursfondBalanserasNyRakning", 30_000),
      ("OverkursfondUtdelning", 20_000),
      ("BalanseratResultatAterbetalningAktieagartillskott", 20_000),
    ):
      assert _movement(table, name) == {"period0": value}
      assert _shown_as_decrease(table, name)
    assert _movement(table, "TotaltAterbetalningAktieagartillskott") == {"period0": 20_000}
    assert _movement(table, "AretsResultatBalanserasNyRakning") == {"period0": 30_000}
    assert _movement(table, "TotaltBalanserasNyRakning") == {"period0": 0}
    # "Ökning av fri överkursfond vid nyemission".
    assert _movement(table, "OverkursfondNyemission") == {"period0": 90_000}
    assert _movement(table, "AktiekapitalNyemission") == {"period0": 10_000}
    assert _movement(table, "TotaltNyemission") == {"period0": 100_000}

  def test_opens_a_loss_as_a_negative_balance_and_adds_up_as_printed(self, document: Document) -> None:
    assert _facts(document.table, "AretsResultatEgetKapital") == {"balans1": -30_000, "balans0": 10_000}
    assert _facts(document.table, "Overkursfond") == {"balans1": 200_000, "balans0": 240_000}
    _assert_adds_up(document.table)

  def test_repeats_no_fact_with_another_value(self, document: Document) -> None:
    """The fund is in the balance sheet, the table and the resultatdisposition."""
    assert len(facts_of(document.xhtml, "Overkursfond", "balans0")) == 3
    assert _conflicting_facts(document.xhtml) == {}


class TestAResultThatEndsOn50Ore:
  """2024's result is 40 000,50 and 2025's a loss of 20 000,50: each rounds away from zero in the balance sheet, so the 40 001 that leaves
  Årets resultat is the 40 001 that reaches Balanserat resultat."""

  @pytest.fixture
  def document(self) -> Document:
    profit, loss = Decimal("40000.5"), Decimal("-20000.5")
    books = Books(
      opening_2024={"2081": 25_000, "2091": 60_000},
      closing_2024={"2081": 25_000, "2091": 60_000, "2099": profit},
      entries_2024=[_closing_entry("2024", profit)],
      closing_2025={"2081": 25_000, "2091": 60_000 + profit, "2099": loss},
      entries_2025=[_entry(("2099", profit, 0), ("2091", 0, profit)), _closing_entry("2025", loss)],
    )
    return _document(*_build_input(books))

  def test_carries_the_result_forward_without_a_krona_left_on_the_row(self, document: Document) -> None:
    assert document.specification_warnings == []
    assert document.warnings == []
    assert _movement(document.table, "BalanseratResultatBalanserasNyRakning") == {"period0": 40_001}
    assert _movement(document.table, "AretsResultatBalanserasNyRakning") == {"period0": -40_001}
    assert _movement(document.table, "TotaltBalanserasNyRakning") == {"period0": 0}

  def test_shows_the_years_result_the_income_statement_shows(self, document: Document) -> None:
    assert _facts(document.xhtml, "AretsResultat")["period0"] == -20_001
    assert _movement(document.table, "AretsResultatAretsResultat") == {"period0": -20_001}
    assert _movement(document.table, "TotaltAretsResultat") == {"period0": -20_001}
    _assert_adds_up(document.table)
    assert _conflicting_facts(document.xhtml) == {}


class TestTheUppskrivningsfond:
  @staticmethod
  def _document(closing: Balances, *entries: EquityEntry) -> Document:
    """The result of 2024 carried forward, `entries` against the fund, a result of 5 000 and the uppskrivna building."""
    books = Books(
      opening_2024={"2081": 25_000, "2085": 100_000, "2091": 60_000},
      closing_2024={"2081": 25_000, "2085": 100_000, "2091": 60_000, "2099": 40_000},
      entries_2024=[_closing_entry("2024", 40_000)],
      closing_2025=closing,
      entries_2025=[_entry(("2099", 40_000, 0), ("2091", 0, 40_000)), *entries, _closing_entry("2025", 5_000)],
      assets_2025={"1119": 70_000},
    )
    return _document(*_build_input(books))

  def test_tags_an_uppskrivning_and_a_fondemission_out_of_the_fund(self) -> None:
    document = self._document(
      {"2081": 75_000, "2085": 120_000, "2091": 100_000, "2099": 5_000},
      _entry(("1119", 70_000, 0), ("2085", 0, 70_000), description="Uppskrivning av byggnad"),
      _entry(("2085", 50_000, 0), ("2081", 0, 50_000), description="Fondemission"),
    )
    table = document.table
    assert document.warnings == []
    # "Ökning av uppskrivningsfond vid uppskrivning av anläggningstillgång".
    assert _movement(table, "UppskrivningsfondUppskrivningAnlaggningstillgang") == {"period0": 70_000}
    assert _movement(table, "TotaltUppskrivningAnlaggningstillgang") == {"period0": 70_000}
    # "Minskning av uppskrivningsfond vid fondemission": the taxonomy spells this concept without the l of Kapital.
    [fact] = facts_of(table, "ForandringEgetKapitaUppskrivningsfondFondemission", "period0")
    assert (fact.value, fact.minus_shown) == (50_000, True)
    assert _movement(table, "UppskrivningsfondFondemission") == {}
    assert _movement(table, "AktiekapitalFondemission") == {"period0": 50_000}
    assert _movement(table, "TotaltFondemission") == {"period0": 0}
    # Aktiekapital, Uppskrivningsfond, Balanserat resultat, Årets resultat, Totalt.
    assert _printed_row(table, "Uppskrivning av anläggningstillgång") == [None, 70_000, None, None, 70_000]
    assert _printed_row(table, "Fondemission") == [50_000, -50_000, None, None, 0]
    _assert_adds_up(table)
    assert _conflicting_facts(document.xhtml) == {}

  def test_prints_a_write_down_against_the_fund_untagged(self) -> None:
    # 30 000 of an earlier uppskrivning is taken back against the fund. The specification shows it on the uppskrivning row; the taxonomy's
    # concept there is "Ökning av uppskrivningsfond ...", which a decrease is not.
    document = self._document(
      {"2081": 25_000, "2085": 70_000, "2091": 100_000, "2099": 5_000},
      _entry(("2085", 30_000, 0), ("1119", 0, 30_000), description="Nedskrivning av uppskriven byggnad"),
    )
    table = document.table
    assert_well_formed(document.xhtml)
    assert [fact for fact in numeric_facts(document.xhtml) if fact.name.endswith("UppskrivningAnlaggningstillgang")] == []
    assert _printed_row(table, "Uppskrivning av anläggningstillgång") == [None, -30_000, None, None, -30_000]
    assert document.warnings == _untagged("Uppskrivning av anläggningstillgång (Uppskrivningsfond)", "Uppskrivning av anläggningstillgång (totalt)")
    # The rest of the table is tagged, and it still adds up as printed.
    assert _movement(table, "TotaltBalanserasNyRakning") == {"period0": 0}
    assert _facts(table, "Uppskrivningsfond") == {"balans1": 100_000, "balans0": 70_000}
    _assert_adds_up(table)


class TestWithoutAConceptAPostOrASpecification:
  @pytest.fixture
  def ixbrl(self) -> Input:
    """The criteria year's input, with its specification at hand to change."""
    return _build_input(CRITERIA_YEAR)[0]

  @staticmethod
  def _specification(ixbrl: Input) -> Input:
    return ixbrl["forvaltningsberattelse"]["eget_kapital_specifikation"]

  def _retained_movements(self, ixbrl: Input) -> Input:
    return next(post["movements"] for post in self._specification(ixbrl)["posts"] if post["concept"] == "BalanseratResultat")

  def test_prints_a_movement_the_taxonomy_has_no_row_for_untagged_and_says_so(self, ixbrl: Input) -> None:
    # 5 000 moved from balanserat resultat to the reservfond: no single row of the taxonomy.
    omforing = "Omföring mellan poster i eget kapital"
    self._specification(ixbrl)["kinds"].append({"kind": "omforing", "label": omforing})
    self._retained_movements(ixbrl)["omforing"] = -5_000
    self._specification(ixbrl)["posts"].append(
      {"concept": "Reservfond", "label": "Reservfond", "bound": True, "opening": 0, "closing": 0, "movements": {"omforing": 5_000}}
    )
    document = _document(ixbrl)
    assert_well_formed(document.xhtml)
    # Aktiekapital, Bunden överkursfond, Balanserat resultat, Årets resultat, Reservfond, Totalt.
    assert _printed_row(document.table, omforing) == [None, None, -5_000, None, 5_000, 0]
    assert document.warnings == _untagged(f"{omforing} (Balanserat resultat)", f"{omforing} (Reservfond)", f"{omforing} (totalt)")

  def test_prints_a_krona_that_rounding_leaves_on_a_transfers_total_untagged(self, ixbrl: Input) -> None:
    """The concept is a change within eget kapital."""
    # The 30 000 carried forward, printed as 30 000 out and 30 001 in.
    self._retained_movements(ixbrl)["resultatdisposition"] = 30_001
    document = _document(ixbrl)
    assert _movement(document.table, "TotaltBalanserasNyRakning") == {}
    assert _printed_row(document.table, "Balanseras i ny räkning") == [None, None, 30_001, -30_000, 1]
    assert document.warnings == _untagged("Balanseras i ny räkning (totalt)")
    # The posts' own facts stay: each says what moved on its post.
    assert _movement(document.table, "BalanseratResultatBalanserasNyRakning") == {"period0": 30_001}
    assert _movement(document.table, "AretsResultatBalanserasNyRakning") == {"period0": -30_000}

  def test_prints_an_increase_on_a_row_whose_concept_is_a_decrease_untagged(self, ixbrl: Input) -> None:
    # A verifikat called a dividend that raises Balanserat resultat.
    self._retained_movements(ixbrl)["utdelning"] = 2_000
    document = _document(ixbrl)
    assert _movement(document.table, "BalanseratResultatUtdelning") == {}
    # The row's other post and its total still decrease: tagged as before.
    assert _movement(document.table, "AretsResultatUtdelning") == {"period0": 10_000}
    assert _movement(document.table, "TotaltUtdelning") == {"period0": 8_000}
    assert _printed_row(document.table, "Vinstutdelning") == [None, None, 2_000, -10_000, -8_000]
    assert document.warnings == _untagged("Vinstutdelning (Balanserat resultat)")

  def test_keeps_the_collapsed_table_without_the_specification(self) -> None:
    """A version locked before it."""
    ixbrl = make_input()
    assert "eget_kapital_specifikation" not in ixbrl["forvaltningsberattelse"]
    assert _movement(generate(ixbrl)["xhtml"], "BalanseratResultatBalanserasNyRakning") == {"period0": 40_000}

  def test_keeps_the_collapsed_table_for_a_specification_without_a_post(self) -> None:
    ixbrl = make_input()
    ixbrl["forvaltningsberattelse"]["eget_kapital_specifikation"] = {
      "source": "ledger",
      "kinds": [],
      "posts": [],
      "placement": "management_report",
      "previous": None,
    }
    assert generate(ixbrl)["xhtml"] == generate(make_input())["xhtml"]

  def test_keeps_the_collapsed_table_for_a_post_the_taxonomy_does_not_hold(self) -> None:
    """The specification of an ekonomisk förening carries Medlemsinsatser, which the aktiebolag's taxonomy has no concept for: the document is
    generated as before, it does not fail on the post."""
    ixbrl = make_input()
    ixbrl["forvaltningsberattelse"]["eget_kapital_specifikation"] = {
      "source": "ledger",
      "kinds": [{"kind": "insatser_inbetalda", "label": "Inbetalda insatser"}, {"kind": "arets_resultat", "label": "Årets resultat"}],
      "posts": [
        {
          "concept": "Medlemsinsatser",
          "label": "Medlemsinsatser",
          "bound": True,
          "opening": 20_000,
          "closing": 25_000,
          "movements": {"insatser_inbetalda": 5_000},
        },
        {
          "concept": "AretsResultatEgetKapital",
          "label": "Årets resultat",
          "bound": False,
          "opening": 0,
          "closing": 120_000,
          "movements": {"arets_resultat": 120_000},
        },
      ],
      "placement": "management_report",
      "previous": None,
    }
    assert generate(ixbrl) == generate(make_input())
