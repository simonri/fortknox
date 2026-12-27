"""The iXBRL input of a fiscal period (src/lib/bokslut/ixbrl/__tests__/build-input.test.ts).

The first class is a comparison year that was never closed in the books (crm#1080). The iXBRL document repeats the comparison year's
equity three times: the balance sheet's jämförelsekolumn, the opening row of "Förändringar i eget kapital" and the movement rows derived
from it. All three read the one K2 mapping, so the derived Årets resultat has to reach each of them, and the duplicated facts must stay
value-identical (TA §2.7.3)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal, cast

import pytest
import pytest_asyncio
from api.annual_report.build_data import AnnualReportStatements, ArsredovisningBuild, ComparisonYear, ShareCapital
from api.annual_report.equity_specification import EquityEntry, EquityEntryLine, EquityYearInput, build_equity_specification, k2_equity_posts
from api.annual_report.ixbrl.entry_points import K3_IXBRL_DISABLED_MESSAGE
from api.annual_report.ixbrl.k2_mapper import K2MappingResult, map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.closing.service import build_ixbrl_input, run_preflight_checks
from api.tests.annual_report.conftest import SetFlags
from api.tests.annual_report.ixbrl_inputs import facts_of, generate
from api.tests.annual_report.report_company import ReportCompany, make_report_company, note
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS
from api.tests.fixtures.payroll import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


TODAY = "2026-03-20"
NEVER_CLOSED = TrialBalancePair(full=PREVIOUS.pre_closing, pre_closing=PREVIOUS.pre_closing)
NOTICE = (
  "Jämförelseåret avslutades aldrig i bokföringen: årets resultat (40000 kr) står kvar på resultatkontona. Årets resultat i jämförelseårets "
  + "balansräkning är därför hämtat från resultaträkningen. Stäm av jämförelsetalen mot föregående års fastställda årsredovisning."
)
# Only what the iXBRL input reads from the report.
REPORT: dict[str, Any] = {
  "company": {"name": "Testbolaget AB", "org_number": "556999-9997", "registered_office": "Sundsvall"},
  "accounting_framework": "k2",
  "forvaltningsberattelse": {
    "description": "Bolaget bedriver konsultverksamhet. Bolaget har sitt säte i Sundsvall.",
    "important_events": "Inga väsentliga händelser har inträffat under räkenskapsåret.",
    "kontrollbalans_required": False,
    "flerarsoversikt": [],
    "resultatdisposition": "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
    "proposed_dividend": 0,
    "resultatdisposition_amounts": {
      "retained_earnings": 100_000,
      "share_premium_reserve": 0,
      "current_year_result": 120_000,
      "total": 220_000,
      "proposed_dividend": 0,
      "carried_forward": 220_000,
    },
    "agm_date": "2026-03-15",
    "agm_disposition_outcome": "proposal_approved",
    "agm_disposition_decision": None,
  },
  "noter": [],
  "disclosures": {
    "long_term_debt_over_five_years": None,
    "securities_pledged": None,
    "contingent_liabilities": None,
    "parent_company_name": None,
    "parent_company_org_number": None,
    "parent_company_city": None,
    "medelantal_anstallda_override": None,
  },
  "warnings": [],
}


def _opened(rows: Sequence[Mapping[str, Any]], opening: Mapping[str, int]) -> list[Any]:
  """A year's full trial balance with the equity it opened on (credit)."""
  return [{**row, "opening_debit": 0, "opening_credit": opening.get(row["account_number"], 0)} for row in rows]


def _entry(entry_id: str, entry_date: str, *lines: tuple[str, int, int]) -> EquityEntry:
  return EquityEntry(entry_id, entry_id, entry_date, None, None, None, [EquityEntryLine(*line) for line in lines])


def _equity_specification(mapping: K2MappingResult, previous: TrialBalancePair | None) -> Any:
  """As the report builds it: 2025 opened with the 2024 result on 2099, balanced it to 2091 and closed 120 000 kr; 2024 closed 40 000 kr,
  unless it was never closed in the books."""
  current = _opened(CURRENT.full, {"2081": 25_000, "2091": 60_000, "2099": 40_000} if previous else {})
  entries = [
    _entry("je-disp", "2025-01-01", ("2099", 40_000, 0), ("2091", 0, 40_000)),
    _entry("je-close", "2025-12-31", ("8999", 120_000, 0), ("2099", 0, 120_000)),
  ]
  closing_2024 = _entry("je-close-2024", "2024-12-31", ("8999", 40_000, 0), ("2099", 0, 40_000))
  return build_equity_specification(
    posts=k2_equity_posts("aktiebolag"),
    current=EquityYearInput("fp1", "2025", "2025-01-01", "2025-12-31", current, entries if previous else []),
    previous=EquityYearInput(
      "fp0",
      "2024",
      "2024-01-01",
      "2024-12-31",
      _opened(previous.full, {"2081": 25_000, "2091": 60_000}),
      [closing_2024] if any(row["account_number"] == "2099" for row in previous.full) else [],
    )
    if previous
    else None,
    balance_sheet=mapping,
  )


@dataclass
class Books:
  """A company with its räkenskapsår on record, and the reports the tests hand to the builder."""

  company: ReportCompany

  def report(
    self,
    previous: TrialBalancePair | None = PREVIOUS,
    *,
    comparison: Literal["loaded", "failed", "none"] = "loaded",
    presentation: Literal["k3"] | None = None,
    overview: Sequence[Mapping[str, Any]] = (),
    **data: Any,
  ) -> ArsredovisningBuild:
    mapping = replace(map_trial_balances_to_k2(CURRENT, previous), presentation=presentation)
    year = None
    if comparison != "none":
      year = ComparisonYear(str(self.company.periods["2024"]), "2024-01-01", "2024-12-31", comparison == "loaded")
    fb = REPORT["forvaltningsberattelse"] | {"flerarsoversikt": list(overview)} | data.pop("forvaltningsberattelse", {})
    report = {**REPORT, "equity_specification": _equity_specification(mapping, previous), "forvaltningsberattelse": fb, **data}
    return ArsredovisningBuild(cast(Any, report), AnnualReportStatements(mapping, year), None, None, "election")

  async def input(self, report: ArsredovisningBuild, **options: Any) -> dict[str, Any]:
    options = {"signature_requests": [], "today_iso": TODAY, **options}
    return await build_ixbrl_input(self.company.session, self.company.company_id, str(self.company.periods["2025"]), report=report, **options)


YEARS = {year: (f"{year}-01-01", f"{year}-12-31") for year in ("2023", "2024", "2025")}


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  return Books(await make_report_company(session, monkeypatch, years={year: YEARS[year] for year in ("2024", "2025")}))


def _jamforelse(warnings: Sequence[str]) -> list[str]:
  return [warning for warning in warnings if "ämförelse" in warning]


class TestAComparisonYearNeverClosedInTheBooks:
  async def test_builds_what_a_closed_year_builds(self, books: Books) -> None:
    derived, closed = await books.input(books.report(NEVER_CLOSED)), await books.input(books.report())
    for part in ("rr", "br", "totals"):
      assert derived[part] == closed[part]
    # The opening row is the comparison year's closing equity; the 40 000 kr result is then balanced in ny räkning. Read as booked, the
    # result was 0 kr and the 40 000 kr an untagged "Övrig förändring".
    equity = derived["forvaltningsberattelse"]["eget_kapital"]
    assert equity == closed["forvaltningsberattelse"]["eget_kapital"]
    assert equity["arets_resultat"] == {"ib": 40_000, "ub": 120_000}
    assert equity["balanserat_resultat"] == {"ib": 60_000, "ub": 100_000}
    assert equity["totalt"] == {"ib": 125_000, "ub": 245_000}
    assert (equity["balanseras_i_ny_rakning"], equity["utdelning"], equity["ovrig_forandring_balanserat"]) == (40_000, 0, 0)
    assert _jamforelse(derived["warnings"]) == [NOTICE]
    assert _jamforelse(closed["warnings"]) == []

  async def test_tags_the_derived_figures_in_the_comparison_contexts(self, books: Books) -> None:
    xhtml = generate(await books.input(books.report(NEVER_CLOSED)))["xhtml"]
    expected = {
      ("AretsResultatEgetKapital", "balans1"): 40_000,
      ("EgetKapital", "balans1"): 125_000,
      ("Tillgangar", "balans1"): 253_000,
      ("EgetKapitalSkulder", "balans1"): 253_000,
      ("AretsResultat", "period1"): 40_000,
      ("ForandringEgetKapitalBalanseratResultatBalanserasNyRakning", "period0"): 40_000,
    }
    assert {key: {fact.value for fact in facts_of(xhtml, *key)} for key in expected} == {key: {value} for key, value in expected.items()}
    assert "Övrig förändring" not in xhtml

  async def test_the_preflight_carries_the_notice_as_a_warning(self, books: Books) -> None:
    preflight = run_preflight_checks(await books.input(books.report(NEVER_CLOSED)), TODAY)
    assert {"code": "ACC-WARN", "severity": "warn", "message": NOTICE} in preflight["warnings"]
    assert {"3005", "ACC-2099"}.isdisjoint(issue["code"] for issue in preflight["errors"])


class TestWhichYearIsTheFirst:
  async def test_a_year_behind_a_gap_is_not(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    books = Books(await make_report_company(session, monkeypatch, years={year: YEARS[year] for year in ("2023", "2025")}))
    ixbrl = await books.input(books.report(None, comparison="none"))
    assert ixbrl["is_first_fiscal_year"] is False
    assert ixbrl["previous_period"] is None

  async def test_a_year_whose_year_before_failed_to_load_is_not(self, books: Books) -> None:
    ixbrl = await books.input(books.report(None, comparison="failed"))
    assert ixbrl["is_first_fiscal_year"] is False
    assert ixbrl["previous_period"] is None
    [warning] = _jamforelse(ixbrl["warnings"])
    assert warning.startswith("Jämförelsesiffror kunde inte hämtas för föregående räkenskapsår")

  async def test_a_lone_year_is(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The app cannot know of years kept elsewhere."""
    books = Books(await make_report_company(session, monkeypatch))
    assert (await books.input(books.report(None, comparison="none")))["is_first_fiscal_year"] is True

  @pytest.mark.parametrize("earlier", ["2023", None])
  async def test_the_preflight_asks_for_comparatives_behind_a_gap(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, earlier: str | None) -> None:
    years = {year: YEARS[year] for year in (earlier, "2025") if year}
    books = Books(await make_report_company(session, monkeypatch, years=years))
    issues = run_preflight_checks(await books.input(books.report(None, comparison="none")), TODAY)["issues"]
    assert {issue["code"] for issue in issues} & {"3006", "3007"} == ({"3006", "3007"} if earlier else set())


ITEM = {"concept": "UppgiftAgareMerAnTioProcentAndelarRoster", "heading": "Ägarförhållanden", "text": "Ägs av Moder AB."}
STATEMENT = {
  "current": {"amounts": {"likvida_medel_ib": 185_000, "likvida_medel_ub": 270_000}, "reconciliation": {"is_reconciled": True}},
  "previous": None,
}


def _k3_report(books: Books, *, complete: bool = False) -> ArsredovisningBuild:
  carried = {"kassaflodesanalys": {"statement": STATEMENT}, "k3_forvaltningsberattelse": [ITEM]} if complete else {}
  return books.report(accounting_framework="k3", presentation="k3" if complete else None, **carried)


class TestAK3Year:
  async def test_stops_with_the_k3_message_while_the_document_is_off(self, books: Books, set_flags: SetFlags) -> None:
    set_flags(k3="true")
    with pytest.raises(ValueError) as stopped:
      await books.input(_k3_report(books))
    assert str(stopped.value) == K3_IXBRL_DISABLED_MESSAGE

  async def test_a_k2_mapping_makes_a_previewable_input(self, books: Books, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    ixbrl = await books.input(_k3_report(books))
    assert ixbrl["entry_point_id"] == "k3-ab-risbs-2021-10-31"
    k3 = ixbrl["k3"]
    assert (k3["forvaltningsberattelse"], k3["cash_flow"], k3["balance_sheet_source"]) == ([], None, "k2_mapping")
    assert k3["equity"]["source"] == "ledger"
    assert "gaap/k3/risbs/2021-10-31" in generate(ixbrl)["xhtml"]

  async def test_takes_the_k3_parts_the_report_has(self, books: Books, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    ixbrl = await books.input(_k3_report(books, complete=True))
    k3 = ixbrl["k3"]
    assert (k3["equity"]["source"], k3["cash_flow"]["source"], k3["balance_sheet_source"]) == ("ledger", "chapter7", "k3_presentation")
    assert k3["forvaltningsberattelse"] == [ITEM]
    # The K3 document reads the specification from its K3 part only.
    assert "eget_kapital_specifikation" not in ixbrl["forvaltningsberattelse"]

  async def test_the_preflight_refuses_a_k2_mapping_only(self, books: Books, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    preview, complete = [
      {issue["code"] for issue in run_preflight_checks(await books.input(_k3_report(books, complete=each)), TODAY)["errors"]} for each in (False, True)
    ]
    assert "ACC-K3-POSTS-SOURCE" in preview
    assert not [code for code in complete if code.endswith("-SOURCE")]

  async def test_a_k2_year_has_no_k3_part(self, books: Books, set_flags: SetFlags) -> None:
    set_flags(k3="true", k3_ixbrl="true")
    ixbrl = await books.input(books.report())
    assert ixbrl["entry_point_id"] == "k2-ab-risbs-2024-09-12"
    assert "k3" not in ixbrl

  async def test_a_k2_year_carries_the_equity_specification_with_k2_row_labels(self, books: Books) -> None:
    specification = (await books.input(books.report()))["forvaltningsberattelse"]["eget_kapital_specifikation"]
    assert specification["source"] == "ledger"
    assert "AretsResultatEgetKapital" in [post["concept"] for post in specification["posts"]]
    labels = [kind["label"] for kind in specification["kinds"]]
    assert "Balanseras i ny räkning" in labels
    assert "Disposition enligt stämmans beslut" not in labels
    # The K2 table shows the year only: the jämförelseår is not stored.
    assert specification["previous"] is None


async def test_the_rows_of_the_avskrivningar_note_are_carried(books: Books) -> None:
  """The document tags them as tuples."""
  rows = [{"label": "Inventarier", "period": "5 år", "post": "InventarierVerktygInstallationer"}]
  principles = {"number": 1, "title": "Redovisnings- och värderingsprinciper", "body": "K2."}
  body = "Avskrivningar görs linjärt över bedömd nyttjandeperiod:\n• Inventarier: 5 år"
  depreciation = {"number": 2, "title": "Avskrivningar", "body": body}
  ixbrl = await books.input(books.report(noter=[principles, {**depreciation, "depreciationPrinciples": rows}]))
  assert ixbrl["noter"] == [principles, {**depreciation, "depreciation_principles": rows}]


class TestWhatTheReportDoesNotSay:
  """What the builder adds to the report, beyond Accounted's cases."""

  async def test_the_overview_repeats_the_mapping_newest_first(self, books: Books) -> None:
    """TA §2.7.3: whatever the PDF rows hold. A year without a known period cannot be tagged."""
    rows = [{"year": year, "net_revenue": 1, "result_after_financial": 2, "soliditet_pct": 3.5} for year in ("2022", "2024", "2025")]
    fb = (await books.input(books.report(overview=rows)))["forvaltningsberattelse"]
    figures = [(row["year"], row["nettoomsattning"], row["resultat_efter_finansiella_poster"]) for row in fb["flerarsoversikt"]]
    assert figures == [("2025", 1_000_000, 151_340), ("2024", 500_000, 60_000)]
    assert fb["flerars_perioder"] == [{"start": "2025-01-01", "end": "2025-12-31"}, {"start": "2024-01-01", "end": "2024-12-31"}]

  async def test_an_overview_that_does_not_start_with_the_year_is_left_out(self, books: Books) -> None:
    rows = [{"year": "2024", "net_revenue": 1, "result_after_financial": 2, "soliditet_pct": 3.5}]
    ixbrl = await books.input(books.report(overview=rows))
    assert ixbrl["forvaltningsberattelse"]["flerarsoversikt"] == []
    assert "Flerårsöversikten kunde inte knytas till räkenskapsperioderna: tabellen utelämnas ur iXBRL-dokumentet." in ixbrl["warnings"]

  async def test_an_unsigned_board_and_a_missing_agm_are_warned_of_and_never_dated(self, books: Books) -> None:
    def slot(name: str, role: str, status: str, signed_at: str | None = None) -> dict[str, Any]:
      return {"signer_name": name, "role": role, "status": status, "signed_at": signed_at}

    report = books.report(forvaltningsberattelse={"agm_date": None, "agm_disposition_outcome": None})
    requests = [
      slot("Karl Erik Berg", "VD", "signed", "2026-02-20T23:30:00Z"),
      slot("Karin Olsson", "Styrelseledamot", "pending"),
      slot("Nils Nej", "Styrelseledamot", "declined"),
    ]
    ixbrl = await books.input(report, signature_requests=requests)
    assert ixbrl["underskrifter"] == {
      "ort": "Sundsvall",
      # The Swedish day of the signature.
      "dateringsdatum": "2026-02-21",
      "signers": [
        {"first_name": "Karl Erik", "last_name": "Berg", "role": "VD", "signed_date": "2026-02-21"},
        {"first_name": "Karin", "last_name": "Olsson", "role": "Styrelseledamot", "signed_date": None},
      ],
      "har_vd": True,
    }
    intyg = ixbrl["faststallelseintyg"]
    assert (intyg["signer_first_name"], intyg["signer_role"], intyg["arsstamma_datum"], intyg["genererat_datum"]) == ("Karl Erik", "VD", None, TODAY)
    assert len(ixbrl["warnings"]) == 3

  async def test_a_draft_filed_with_another_dividend_states_it_everywhere(self, books: Books) -> None:
    ixbrl = await books.input(books.report(), proposed_dividend=Decimal("230000.4"))
    disposition = ixbrl["forvaltningsberattelse"]["resultatdisposition"]
    assert (disposition["utdelning"], disposition["balanseras_i_ny_rakning"]) == (230_000, -10_000)
    assert "Föreslagen utdelning (230000 kr) överstiger fritt eget kapital (220000 kr)." in ixbrl["warnings"]

  async def test_the_disclosures_and_the_registered_share_capital(self, books: Books) -> None:
    disclosures = {**REPORT["disclosures"], "parent_company_name": "Moder AB", "parent_company_city": "Umeå", "medelantal_anstallda_override": 7}
    report = replace(books.report(disclosures=disclosures), share_capital=ShareCapital(Decimal(25_000), 250))
    ixbrl = await books.input(report)
    assert ixbrl["disclosures"] == {
      "long_term_debt_over_five_years": 0,
      "securities_pledged": "Inga.",
      "contingent_liabilities": "Inga.",
      "parent_company": "Moderföretag: Moder AB. Säte: Umeå.",
      "aktiekapital_not": {"aktiekapital": 25_000, "antal_aktier": 250},
    }
    assert ixbrl["medelantal_anstallda"] == {"current": 7, "previous": 0}


class TestWhenTheEmployeesCannotBeRead:
  """Medelantal anställda is then what the report's note states."""

  @pytest.fixture(autouse=True)
  def failing_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(session: AsyncSession, company_id: Any) -> Any:
      return await session.execute(text("SELECT no_such_column FROM employees"))

    monkeypatch.setattr("api.annual_report.repository.employment_windows", fail)

  @pytest.mark.parametrize(
    ("body", "figure"),
    [
      ("Under räkenskapsåret har medeltalet anställda uppgått till 7.", 7),
      ("Medeltalet har uppgått till 4,5 personer.", 4.5),
      ("Medeltalet har UPPGÅTT TILL 4.5 personer.", 4.5),
      ("Medeltalet har uppgått till 1.234,5.", 0),
      ("Bolaget har inte haft några anställda under räkenskapsåret.", 0),
    ],
  )
  async def test_the_figure_is_the_notes(self, books: Books, body: str, figure: float) -> None:
    noter = [
      {"number": 1, "title": "Redovisnings- och värderingsprinciper", "body": "uppgått till 99"},
      {"number": 2, "title": "Medelantal anställda", "body": body},
    ]
    ixbrl = await books.input(books.report(noter=noter))
    assert ixbrl["medelantal_anstallda"] == {"current": figure, "previous": None}
    # The failed read left the session usable.
    assert await books.company.session.scalar(text("SELECT 1")) == 1

  async def test_no_note_is_0_and_keeps_last_years_manual_figure(self, books: Books) -> None:
    await books.company.write_narrative("2024", medelantal_anstallda_override=3)
    ixbrl = await books.input(books.report())
    assert ixbrl["medelantal_anstallda"] == {"current": 0, "previous": 3}

  async def test_the_report_is_still_built_without_employees_and_its_note_gives_the_figure(self, books: Books) -> None:
    """The live path hands build_ixbrl_input no report: it reads the employees for the report too."""
    company = books.company
    await company.write_narrative(medelantal_anstallda_override=3)
    ixbrl = await build_ixbrl_input(company.session, company.company_id, str(company.periods["2025"]), signature_requests=[], today_iso=TODAY)
    assert ixbrl["medelantal_anstallda"]["current"] == 3

  async def test_the_note_of_a_report_built_meanwhile_counts_no_employees(self, books: Books) -> None:
    company = books.company
    await insert_employee(company.session, company.company_id, company.user_id, employment_start=date(2025, 1, 1), employment_degree=100)
    assert "inte haft några anställda" in note(await company.build(), "Medelantal anställda")["body"]
