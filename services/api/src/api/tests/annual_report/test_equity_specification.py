"""src/lib/bokslut/arsredovisning/__tests__/equity-specification.test.ts: the specification of changes in equity, built from
the year's verifikat and tied to the balance sheet."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from typing import Any, cast

from api.annual_report.equity_specification import (
  EgetKapitalForandring,
  EquityEntry,
  EquityEntryLine,
  EquityMovementOverrides,
  EquityYearInput,
  IbUb,
  build_equity_specification,
  compute_equity_specification_year,
  equity_account_numbers,
  equity_specification_issues,
  equity_specification_table,
  k2_equity_posts,
  k2_equity_table_input,
)
from api.annual_report.ixbrl.k2_mapper import BR_SECTION_CONCEPTS, ConceptAmount, K2MappingResult
from api.annual_report.types import EquityPostYear, EquitySpecificationYear
from api.reports.income_definitions import AccountRange

type Amount = int | Decimal

POSTS = k2_equity_posts("aktiebolag")
_numbers = count(1)


def _tb(account: str, opening: Amount, closing: Amount) -> Any:
  """Credit-positive amounts in, debit/credit columns out."""
  return {
    "account_number": account,
    "opening_debit": max(-opening, 0),
    "opening_credit": max(opening, 0),
    "closing_debit": max(-closing, 0),
    "closing_credit": max(closing, 0),
  }


def _entry(
  *lines: tuple[str, Amount, Amount], entry_id: str | None = None, voucher: str | None = None, source_type: str = "manual", reverses_id: str | None = None
) -> EquityEntry:
  number = next(_numbers)
  return EquityEntry(
    entry_id or f"je-{number}", voucher or f"A{number}", "2026-03-01", None, source_type, reverses_id, [EquityEntryLine(*line) for line in lines]
  )


def _year(tb_rows: Sequence[Any], entries: Sequence[EquityEntry], closing: Mapping[str, Decimal] | None = None) -> EquityYearInput:
  return EquityYearInput("fp-2026", "2026", "2026-01-01", "2026-12-31", tb_rows, entries, closing)


def _previous_year(tb_rows: Sequence[Any], entries: Sequence[EquityEntry]) -> EquityYearInput:
  return EquityYearInput("fp-2025", "2025", "2025-01-01", "2025-12-31", tb_rows, entries)


def _balance_sheet(current: Mapping[str, int], previous: Mapping[str, int] | None) -> K2MappingResult:
  """Only what the specification reads."""
  concepts = [*current, *(concept for concept in previous or {} if concept not in current)]

  def amount(now: int, before: int | None) -> ConceptAmount:
    return ConceptAmount(Decimal(now), None if before is None else Decimal(before))

  return cast(
    K2MappingResult,
    SimpleNamespace(
      br={concept: amount(current.get(concept, 0), None if previous is None else previous.get(concept, 0)) for concept in concepts},
      totals=SimpleNamespace(eget_kapital=amount(sum(current.values()), None if previous is None else sum(previous.values()))),
    ),
  )


def _compute(year: EquityYearInput, overrides: EquityMovementOverrides | None = None, warnings: list[str] | None = None) -> EquitySpecificationYear:
  return compute_equity_specification_year(POSTS, year, overrides or {}, [] if warnings is None else warnings)


def _by_concept(year: EquitySpecificationYear) -> dict[str, EquityPostYear]:
  return {post["concept"]: post for post in year["posts"]}


def _movements(year: EquitySpecificationYear) -> dict[str, Any]:
  return {post["concept"]: post["movements"] for post in year["posts"]}


def _figures(post: EquityPostYear) -> tuple[Any, Any, Any]:
  return post["opening"], post["movements"], post["closing"]


class TestK2EquityPosts:
  def test_covers_exactly_the_equity_concepts_of_the_k2_balance_sheet_with_the_mapper_ranges(self) -> None:
    layout = [*BR_SECTION_CONCEPTS["bundetEgetKapital"], *BR_SECTION_CONCEPTS["frittEgetKapital"]]
    assert [post.concept for post in POSTS] == [concept for concept in layout if concept not in ("Medlemsinsatser", "Forlagsinsatser")]
    assert AccountRange("2088", "2089") in next(post for post in POSTS if post.concept == "Reservfond").ranges
    assert equity_account_numbers(POSTS) == [str(number) for number in range(2080, 2100)]

  def test_gives_an_ekonomisk_forening_its_insatser_posts_and_no_share_capital(self) -> None:
    concepts = [post.concept for post in k2_equity_posts("ekonomisk_forening")]
    assert "Medlemsinsatser" in concepts
    assert "Forlagsinsatser" in concepts
    assert "Aktiekapital" not in concepts


class TestClassificationByAccountAndCounterMovement:
  def test_reads_the_year_from_the_books_disposition_dividend_result(self) -> None:
    entries = [
      # Last year's result balanced (2099 -> 2098) at year start.
      _entry(("2099", 120_000, 0), ("2098", 0, 120_000), source_type="result_appropriation"),
      # The dividend the stämma decided, booked to 2898 and paid.
      _entry(("2098", 50_000, 0), ("2898", 0, 50_000)),
      # The year's result closed into 2099.
      _entry(("8999", 90_000, 0), ("2099", 0, 90_000), source_type="year_end"),
    ]
    spec = _compute(_year([_tb("2081", 25_000, 25_000), _tb("2098", 200_000, 270_000), _tb("2099", 120_000, 90_000)], entries))
    posts = _by_concept(spec)
    assert _figures(posts["BalanseratResultat"]) == (200_000, {"resultatdisposition": 120_000, "utdelning": -50_000}, 270_000)
    assert _figures(posts["AretsResultatEgetKapital"]) == (120_000, {"resultatdisposition": -120_000, "arets_resultat": 90_000}, 90_000)
    assert _figures(posts["Aktiekapital"]) == (25_000, {}, 25_000)
    assert spec["totals"] == {"opening": 345_000, "closing": 385_000, "movements": {"utdelning": -50_000, "arets_resultat": 90_000}}
    assert spec["unclassified"] == []

  def test_names_an_aktieagartillskott_a_tillskott_not_a_nyemission(self) -> None:
    spec = _compute(_year([_tb("2093", 0, 100_000)], [_entry(("1930", 100_000, 0), ("2093", 0, 100_000))]))
    assert spec["totals"]["movements"] == {"aktieagartillskott": 100_000}

  def test_reads_a_share_issue_at_a_premium_as_nyemission_on_both_posts(self) -> None:
    entries = [_entry(("1930", 150_000, 0), ("2081", 0, 50_000), ("2097", 0, 100_000))]
    movements = _movements(_compute(_year([_tb("2081", 50_000, 100_000), _tb("2097", 0, 100_000)], entries)))
    assert movements["Aktiekapital"] == {"nyemission": 50_000}
    assert movements["Overkursfond"] == {"nyemission": 100_000}

  def test_reads_a_fondemission_and_other_transfers_between_equity_posts_as_omforingar(self) -> None:
    entries = [_entry(("2098", 50_000, 0), ("2081", 0, 50_000)), _entry(("2086", 10_000, 0), ("2098", 0, 10_000))]
    spec = _compute(_year([_tb("2081", 50_000, 100_000), _tb("2086", 10_000, 0), _tb("2098", 100_000, 60_000)], entries))
    assert spec["totals"]["movements"] == {}
    movements = _movements(spec)
    assert movements["Aktiekapital"] == {"fondemission": 50_000}
    assert movements["Reservfond"] == {"omforing": -10_000}
    assert movements["BalanseratResultat"] == {"fondemission": -50_000, "omforing": 10_000}

  def test_splits_a_combined_disposition_and_dividend_into_its_two_kinds(self) -> None:
    entries = [_entry(("2099", 100_000, 0), ("2098", 0, 70_000), ("2898", 0, 30_000))]
    spec = _compute(_year([_tb("2098", 0, 70_000), _tb("2099", 100_000, 0)], entries))
    assert _movements(spec)["AretsResultatEgetKapital"] == {"utdelning": -30_000, "resultatdisposition": -70_000}
    assert spec["totals"]["movements"] == {"utdelning": -30_000}

  def test_leaves_a_direct_to_equity_correction_unclassified_and_says_so_never_calling_it_a_dividend(self) -> None:
    warnings: list[str] = []
    entries = [_entry(("2091", 40_000, 0), ("1510", 0, 40_000), entry_id="je-fel", voucher="A17")]
    spec = _compute(_year([_tb("2091", 100_000, 60_000)], entries), {}, warnings)
    assert spec["totals"]["movements"] == {"ovrigt": -40_000}
    assert [(entry["journal_entry_id"], entry["voucher"], entry["amount"]) for entry in spec["unclassified"]] == [("je-fel", "A17", -40_000)]
    assert "A17" in " ".join(warnings)

  def test_takes_the_users_classification_of_such_a_verifikat(self) -> None:
    entries = [_entry(("2091", 40_000, 0), ("1510", 0, 40_000), entry_id="je-fel")]
    spec = _compute(_year([_tb("2091", 100_000, 60_000)], entries), {"je-fel": "rattelse_av_fel"})
    assert spec["totals"]["movements"] == {"rattelse_av_fel": -40_000}
    assert spec["unclassified"] == []

  def test_gives_a_storno_the_kind_of_the_verifikat_it_reverses(self) -> None:
    original = _entry(("1930", 100_000, 0), ("2093", 0, 100_000), entry_id="je-orig")
    storno = _entry(("1930", 0, 100_000), ("2093", 100_000, 0), entry_id="je-storno", reverses_id="je-orig", source_type="storno")
    spec = _compute(_year([_tb("2093", 0, 0)], [storno, original]))
    assert spec["posts"] == []
    assert spec["totals"]["movements"] == {}

  def test_shows_what_the_verifikat_cannot_explain_as_ovriga_forandringar_with_a_warning(self) -> None:
    warnings: list[str] = []
    spec = _compute(_year([_tb("2091", 100_000, 90_000)], []), {}, warnings)
    assert spec["totals"]["movements"] == {"ovrigt": -10_000}
    assert "kunde inte knytas" in warnings[0]

  def test_presents_a_comparison_year_never_closed_here_with_the_result_derived_and_the_carried_2099_balance_moved(self) -> None:
    # 2099 held 30 000 carried in and untouched; the year's result 80 000 is still on the result accounts. The mapper presents
    # Årets resultat 80 000 and Balanserat resultat 130 000 (100 000 + the carried 30 000).
    presented = {"BalanseratResultat": Decimal(130_000), "AretsResultatEgetKapital": Decimal(80_000)}
    spec = _compute(_year([_tb("2098", 100_000, 100_000), _tb("2099", 30_000, 30_000)], [], presented))
    assert spec["derived"] is True
    posts = _by_concept(spec)
    assert _figures(posts["BalanseratResultat"]) == (100_000, {"omforing": 30_000}, 130_000)
    assert _figures(posts["AretsResultatEgetKapital"]) == (30_000, {"omforing": -30_000, "arets_resultat": 80_000}, 80_000)
    assert spec["totals"]["movements"] == {"arets_resultat": 80_000}


CURRENT = _year(
  [_tb("2081", 25_000, 25_000), _tb("2098", 200_000, 320_000), _tb("2099", 120_000, 90_000)],
  [_entry(("2099", 120_000, 0), ("2098", 0, 120_000)), _entry(("8999", 90_000, 0), ("2099", 0, 90_000), source_type="year_end")],
)
PREVIOUS = _previous_year(
  [_tb("2081", 25_000, 25_000), _tb("2098", 200_000, 200_000), _tb("2099", 0, 120_000)],
  [_entry(("8999", 120_000, 0), ("2099", 0, 120_000), source_type="year_end")],
)
LAST_YEAR = {"Aktiekapital": 25_000, "BalanseratResultat": 200_000, "AretsResultatEgetKapital": 120_000}
MAPPING = _balance_sheet({"Aktiekapital": 25_000, "BalanseratResultat": 320_000, "AretsResultatEgetKapital": 90_000}, LAST_YEAR)


class TestBuildEquitySpecificationAndIntegrity:
  def test_builds_both_years_lists_the_kinds_present_and_ties_to_the_balance_sheet(self) -> None:
    spec = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING)
    assert spec["placement"] == "management_report"
    assert spec["kinds"] == ["resultatdisposition", "arets_resultat"]
    assert spec["previous"] is not None
    assert spec["previous"]["totals"]["closing"] == 345_000
    assert spec["current"]["totals"]["closing"] == 435_000
    assert spec["warnings"] == []
    assert equity_specification_issues(spec, MAPPING) == []

  def test_fails_loudly_when_the_balance_sheet_shows_another_equity(self) -> None:
    drifted = _balance_sheet({"Aktiekapital": 25_000, "BalanseratResultat": 319_000, "AretsResultatEgetKapital": 90_000}, LAST_YEAR)
    spec = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=drifted)
    assert spec["integrity_issues"] == [
      "Balanserat resultat 2026: bokföringen 320\u00a0000 kr, balansräkningen 319\u00a0000 kr.",
      "Eget kapital 2026: bokföringen 435\u00a0000 kr, balansräkningen 434\u00a0000 kr.",
    ]
    assert len(equity_specification_issues(spec, drifted)) == 2
    # A specification built against one balance sheet does not tie to another.
    clean = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING)
    assert equity_specification_issues(clean, drifted) == [
      "Balanserat resultat 2026: specifikationen 320\u00a0000 kr, balansräkningen 319\u00a0000 kr.",
      "Eget kapital 2026: specifikationen 435\u00a0000 kr, balansräkningen 434\u00a0000 kr.",
    ]

  def test_warns_when_the_year_does_not_open_on_last_years_close(self) -> None:
    broken = replace(CURRENT, tb_rows=[_tb("2081", 25_000, 25_000), _tb("2098", 190_000, 310_000), _tb("2099", 120_000, 90_000)])
    balance_sheet = _balance_sheet({"Aktiekapital": 25_000, "BalanseratResultat": 310_000, "AretsResultatEgetKapital": 90_000}, LAST_YEAR)
    spec = build_equity_specification(posts=POSTS, current=broken, previous=PREVIOUS, balance_sheet=balance_sheet)
    # The table opens on last year's close (the comparison column) and shows the gap the books leave as Övriga förändringar,
    # with a warning.
    retained = _by_concept(spec["current"])["BalanseratResultat"]
    assert _figures(retained) == (200_000, {"resultatdisposition": 120_000, "ovrigt": -10_000}, 310_000)
    assert "kontrollera att året öppnar på föregående års utgående balans" in " ".join(spec["warnings"])

  def test_renders_the_year_as_one_table_from_opening_to_closing(self) -> None:
    spec = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING)
    table = equity_specification_table(spec["current"])
    assert [column.label for column in table.columns] == ["Aktiekapital", "Balanserat resultat", "Årets resultat"]
    assert [row.label for row in table.rows] == [
      "Belopp vid årets ingång",
      "Disposition enligt stämmans beslut",
      "Årets resultat",
      "Belopp vid årets utgång",
    ]
    assert (table.rows[1].cells, table.rows[1].total) == ([0, 120_000, -120_000], 0)
    assert (table.rows[3].cells, table.rows[3].total) == ([25_000, 320_000, 90_000], 435_000)

  def test_names_the_rows_as_the_k2_taxonomy_does_for_a_k2_year_with_the_same_figures(self) -> None:
    spec = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING)
    k2, general = equity_specification_table(spec["current"], "k2"), equity_specification_table(spec["current"])
    assert [row.label for row in k2.rows] == ["Belopp vid årets ingång", "Balanseras i ny räkning", "Årets resultat", "Belopp vid årets utgång"]
    assert [(row.key, row.cells, row.total) for row in k2.rows] == [(row.key, row.cells, row.total) for row in general.rows]

  def test_names_the_k2_row_labels_on_the_report_only_when_asked_to_so_an_older_report_is_told_apart(self) -> None:
    spec = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING)
    labelled = build_equity_specification(posts=POSTS, current=CURRENT, previous=PREVIOUS, balance_sheet=MAPPING, row_labels="k2")
    assert "row_labels" not in spec
    assert labelled.get("row_labels") == "k2"


class TestPresentationInWholeKronor:
  def test_rounds_the_movements_so_each_column_ties_to_the_balance_sheets_whole_krona_figure(self) -> None:
    current = _year(
      [_tb("2098", Decimal("100000.4"), Decimal("100100.6")), _tb("2099", 0, 0)],
      [_entry(("1930", Decimal("100.2"), 0), ("2098", 0, Decimal("100.2")))],
    )
    balance_sheet = _balance_sheet({"BalanseratResultat": 100_101}, None)
    spec = build_equity_specification(posts=POSTS, current=current, previous=None, balance_sheet=balance_sheet)
    opening, movements, closing = _figures(_by_concept(spec["current"])["BalanseratResultat"])
    assert (opening, closing) == (100_000, 100_101)
    assert opening + sum(movements.values()) == closing
    assert spec["integrity_issues"] == []

  def test_rounds_a_figure_and_its_negative_alike_so_a_result_on_50_ore_leaves_no_krona_on_its_disposition(self) -> None:
    # Last year's result of 40 000,50 is carried forward and this year's is a loss of 20 000,50. The balance sheet rounds a half
    # away from zero whatever the sign (ixbrl/whole_kronor.py): 40 001 and -20 001.
    profit, loss = Decimal("40000.5"), Decimal("20000.5")
    current = _year(
      [_tb("2081", 25_000, 25_000), _tb("2098", 60_000, Decimal("100000.5")), _tb("2099", profit, -loss)],
      [_entry(("2099", profit, 0), ("2098", 0, profit)), _entry(("2099", loss, 0), ("8999", 0, loss), source_type="year_end")],
    )
    previous = _previous_year(
      [_tb("2081", 25_000, 25_000), _tb("2098", 60_000, 60_000), _tb("2099", 0, profit)],
      [_entry(("8999", profit, 0), ("2099", 0, profit), source_type="year_end")],
    )
    mapping = _balance_sheet(
      {"Aktiekapital": 25_000, "BalanseratResultat": 100_001, "AretsResultatEgetKapital": -20_001},
      {"Aktiekapital": 25_000, "BalanseratResultat": 60_000, "AretsResultatEgetKapital": 40_001},
    )
    spec = build_equity_specification(posts=POSTS, current=current, previous=previous, balance_sheet=mapping)
    movements = _movements(spec["current"])
    # What leaves Årets resultat is what reaches Balanserat resultat, and the year's result is the balance sheet's, not a krona
    # beside it.
    assert movements["BalanseratResultat"] == {"resultatdisposition": 40_001}
    assert movements["AretsResultatEgetKapital"] == {"resultatdisposition": -40_001, "arets_resultat": -20_001}
    assert spec["current"]["totals"]["movements"] == {"arets_resultat": -20_001}
    assert spec["warnings"] == []
    assert equity_specification_issues(spec, mapping) == []


class TestK2EquityTableInput:
  def test_reproduces_the_old_derivation_for_an_ordinary_year(self) -> None:
    current = _year(
      [_tb("2081", 25_000, 25_000), _tb("2098", 200_000, 270_000), _tb("2099", 120_000, 90_000)],
      [
        _entry(("2099", 120_000, 0), ("2098", 0, 120_000)),
        _entry(("2098", 50_000, 0), ("2898", 0, 50_000)),
        _entry(("8999", 90_000, 0), ("2099", 0, 90_000)),
      ],
    )
    balance_sheet = _balance_sheet({"Aktiekapital": 25_000, "BalanseratResultat": 270_000, "AretsResultatEgetKapital": 90_000}, LAST_YEAR)
    table = k2_equity_table_input(build_equity_specification(posts=POSTS, current=current, previous=PREVIOUS, balance_sheet=balance_sheet))
    assert table == EgetKapitalForandring(
      aktiekapital=IbUb(Decimal(25_000), Decimal(25_000)),
      balanserat_resultat=IbUb(Decimal(200_000), Decimal(270_000)),
      arets_resultat=IbUb(Decimal(120_000), Decimal(90_000)),
      totalt=IbUb(Decimal(345_000), Decimal(385_000)),
      ovriga_poster=IbUb(Decimal(0), Decimal(0)),
      balanseras_i_ny_rakning=Decimal(120_000),
      utdelning=Decimal(50_000),
      forandring_aktiekapital=Decimal(0),
      ovrig_forandring_balanserat=Decimal(0),
      arets_resultat_rorelse=Decimal(90_000),
    )

  def test_no_longer_calls_a_fall_in_balanserat_resultat_that_is_not_a_dividend_a_dividend(self) -> None:
    current = _year([_tb("2098", 200_000, 160_000), _tb("2099", 0, 0)], [_entry(("2098", 40_000, 0), ("1510", 0, 40_000))])
    balance_sheet = _balance_sheet({"BalanseratResultat": 160_000}, None)
    table = k2_equity_table_input(build_equity_specification(posts=POSTS, current=current, previous=None, balance_sheet=balance_sheet))
    assert table.utdelning == 0
    assert table.ovrig_forandring_balanserat == -40_000

  def test_does_not_read_an_imported_share_capital_as_a_nyemission_in_the_first_year(self) -> None:
    current = _year([_tb("2081", 25_000, 25_000)], [])
    balance_sheet = _balance_sheet({"Aktiekapital": 25_000}, None)
    table = k2_equity_table_input(build_equity_specification(posts=POSTS, current=current, previous=None, balance_sheet=balance_sheet))
    assert table.forandring_aktiekapital == 0
