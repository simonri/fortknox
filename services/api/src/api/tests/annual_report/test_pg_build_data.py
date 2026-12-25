"""src/lib/bokslut/arsredovisning/__tests__/arsredovisning-k3.test.ts: the årsredovisning of a year under K2 and K3, against
Postgres. The trial balances, the kassaflödesanalys, the registers in Avtal och åtaganden and the asset register are planted
(report_company.py)."""

import json
import re
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.annual_report import company_facts_repository, k3_notes, repository
from api.annual_report.build_data import K3_CASH_FLOW_FAILED_WARNING, K3_CASH_FLOW_TAX_ALLOCATION_WARNING
from api.annual_report.report_notes import resolve_medelantal_note
from api.reports.cash_flow_tax import CashFlowTaxAllocationError
from api.tests.annual_report.report_company import ReportCompany, closing_row, make_report_company, note, tb_row
from api.tests.fixtures.payroll import insert_employee
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FRAMEWORKS = pytest.mark.parametrize("framework", ["k2", "k3"])
MULTI_YEAR = json.loads((Path(__file__).parent / "snapshots" / "arsredovisning_k3_multiyear.json").read_text())
FOUR_YEARS = {str(year): (f"{year}-01-01", f"{year}-12-31") for year in (2022, 2023, 2024, 2025)}


def principles(data: Any) -> str:
  return next(entry["body"] for entry in data["noter"] if entry["title"].startswith("Redovisnings"))


class TestTheRegistersInAvtalOchAtaganden:
  REGISTERS = {
    "securities_pledged": "Företagsinteckningar 500 000 kr.",
    "contingent_liabilities": "Borgensförbindelser 300 000 kr.",
    "parent_company": {"name": "Ägarbolaget AB", "org_number": "559000-0000", "city": "Stockholm"},
  }

  @FRAMEWORKS
  async def test_write_the_sakerheter_eventualforpliktelser_and_parent_notes(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await make_report_company(session, monkeypatch, framework)
    company.register_texts = self.REGISTERS
    data = await company.build()
    assert company.register_calls == ["2025-12-31"]
    assert note(data, "Ställda säkerheter")["body"] == "Företagsinteckningar 500 000 kr."
    assert note(data, "Eventualförpliktelser")["body"] == "Borgensförbindelser 300 000 kr."
    assert note(data, "Koncernförhållanden")["body"] == "Moderföretag: Ägarbolaget AB. Organisationsnummer: 559000-0000. Säte: Stockholm."
    assert data["disclosures"]["from_registers"] == self.REGISTERS
    # The narrative fields stay what the person wrote (here nothing).
    assert data["disclosures"]["securities_pledged"] is None

  async def test_leave_the_document_as_before_when_nothing_is_registered(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    data = await (await make_report_company(session, monkeypatch)).build()
    assert note(data, "Ställda säkerheter")["body"] == "Inga."
    assert note(data, "Koncernförhållanden") is None
    assert "from_registers" not in data["disclosures"]


class TestMedelantalAnstalldaOverride:
  @FRAMEWORKS
  async def test_without_an_override_the_note_reports_no_employees(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str) -> None:
    data = await (await make_report_company(session, monkeypatch, framework)).build()
    assert "inte haft några anställda" in note(data, "Medelantal anställda")["body"]
    assert data["disclosures"]["medelantal_anstallda_override"] is None

  @FRAMEWORKS
  async def test_a_manual_figure_on_the_narrative_replaces_the_computed_note(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await make_report_company(session, monkeypatch, framework)
    await company.write_narrative(medelantal_anstallda_override=1)
    data = await company.build()
    assert note(data, "Medelantal anställda")["body"] == "Under räkenskapsåret har medeltalet anställda uppgått till 1."
    assert data["disclosures"]["medelantal_anstallda_override"] == 1

  async def test_counts_the_registered_employees_by_time_and_degree(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch)
    for degree in (100, 50, 50):
      await insert_employee(session, company.company_id, company.user_id, employment_start=date(2025, 1, 1), employment_degree=degree)
    assert note(await company.build(), "Medelantal anställda")["body"] == "Under räkenskapsåret har medeltalet anställda uppgått till 2."


class TestSate:
  async def test_prints_registered_office_as_sate_never_the_postal_town(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, registered_office="Sateskommunen", city="Postorten")
    assert (await company.build())["company"]["registered_office"] == "Sateskommunen"

  async def test_carries_no_sate_when_none_is_stored(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    for registered_office in (None, "  "):
      company = await make_report_company(session, monkeypatch, registered_office=registered_office, city="Postorten")
      data = await company.build()
      assert data["company"]["registered_office"] is None
      assert "Postorten" not in str(data)


class TestK3:
  @pytest_asyncio.fixture
  async def company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
    return await make_report_company(session, monkeypatch, "k3")

  async def test_records_the_framework_in_the_output(self, company: ReportCompany) -> None:
    assert (await company.build())["accounting_framework"] == "k3"

  async def test_includes_a_kassaflodesanalys(self, company: ReportCompany) -> None:
    cash_flow = (await company.build())["kassaflodesanalys"]
    assert cash_flow["total_cash_flow"] == 300_000
    assert cash_flow["reconciliation"]["is_reconciled"] is True
    # The report carries the period itself.
    assert "fiscal_period_id" not in cash_flow

  async def test_preserves_an_unallocatable_tax_explanation_instead_of_blaming_bank_balances(self, company: ReportCompany) -> None:
    company.cash_flow_error = CashFlowTaxAllocationError()
    data = await company.build()
    assert "kassaflodesanalys" not in data
    assert K3_CASH_FLOW_TAX_ALLOCATION_WARNING in data["warnings"]
    assert K3_CASH_FLOW_FAILED_WARNING not in data["warnings"]

  async def test_any_other_kassaflodesanalys_failure_is_a_warning_and_the_notice_promises_none(self, company: ReportCompany) -> None:
    company.cash_flow_error = RuntimeError("no opening balance")
    data = await company.build()
    assert "kassaflodesanalys" not in data
    assert K3_CASH_FLOW_FAILED_WARNING in data["warnings"]
    assert not any("PDF:en innehåller kassaflödesanalys" in warning for warning in data["warnings"])

  async def test_prints_the_equity_specification_in_forvaltningsberattelsen_by_default(self, company: ReportCompany) -> None:
    data = await company.build()
    assert data["equity_specification"]["placement"] == "management_report"
    assert "equity_changes_statement" not in data
    # A K3 report prints the general row labels: it names no label set.
    assert "row_labels" not in data["equity_specification"]

  async def test_emits_the_k3_style_redovisningsprinciper_note(self, company: ReportCompany) -> None:
    assert "BFNAR 2012:1" in principles(await company.build())

  async def test_emits_an_uppskjutna_skatter_note_with_the_2240_movement(self, company: ReportCompany) -> None:
    body = note(await company.build(), "Uppskjutna skatter")["body"]
    assert re.search(r"Ingående saldo.*50", body)
    assert re.search(r"Utgående saldo.*70", body)

  async def test_the_principles_acknowledge_the_2240_balance_the_movement_note_discloses(self, company: ReportCompany) -> None:
    data = await company.build()
    assert note(data, "Uppskjutna skatter")
    assert "konto 2240" in principles(data)
    assert "Uppskjutna skatter" in principles(data)
    assert "särredovisas inte" not in principles(data)

  async def test_discloses_an_uppskjuten_skattefordran_on_1370(self, company: ReportCompany) -> None:
    company.plant_rows(tb_row("1370", "Uppskjuten skattefordran", opening=10_000, debit=30_900), tb_row("8940", "Uppskjuten skatt", credit=30_900))
    data = await company.build()
    body = note(data, "Uppskjutna skatter")["body"]
    assert re.search(r"Ingående saldo \(1370\): 10\s000 kr", body)
    assert re.search(r"Årets förändring: 30\s900 kr", body)
    assert re.search(r"Utgående saldo \(1370\): 40\s900 kr", body)
    assert re.search(r"\(8940\): \u221230\s900 kr", body)
    assert "2240" not in body
    assert "Uppskjuten skattefordran redovisas på konto 1370." in principles(data)
    assert "särredovisas inte" not in principles(data)

  async def test_denies_the_split_in_the_principles_when_no_deferred_tax_is_booked(self, company: ReportCompany) -> None:
    company.plant_rows()
    data = await company.build()
    assert note(data, "Uppskjutna skatter") is None
    assert "Uppskjuten skatt hänförlig till obeskattade reserver särredovisas inte i juridisk person" in principles(data)
    assert "2240" not in principles(data)

  async def test_keeps_the_pair_consistent_when_the_provision_is_fully_reversed(self, company: ReportCompany) -> None:
    company.plant_rows(tb_row("2240", "Uppskjuten skatteskuld", opening=-50_000, debit=50_000), tb_row("8940", "Uppskjuten skatt", credit=50_000))
    data = await company.build()
    assert "Utgående saldo (2240): 0 kr" in note(data, "Uppskjutna skatter")["body"]
    assert "särredovisas inte" not in principles(data)
    assert "i balansräkningen" not in principles(data)

  async def test_unreadable_deferred_tax_is_a_warning_and_no_claim(self, company: ReportCompany, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not a TS case: buildK3Noter's branch for a failed deriveLatentTaxMovement."""

    def fail(_rows: Any) -> Any:
      raise ArithmeticError("boom")

    monkeypatch.setattr(k3_notes, "_deferred_tax_in_books", fail)
    data = await company.build()
    assert k3_notes.DEFERRED_TAX_FAILED_WARNING in data["warnings"]
    assert note(data, "Uppskjutna skatter") is None
    assert "Uppskjuten skatt" not in principles(data)

  async def test_drops_the_blanket_operational_claim_for_a_finance_leased_asset_on_1227(self, company: ReportCompany) -> None:
    company.plant_rows(closing_row("1227", "Finansiellt leasade inventarier", 180_000, 0))
    body = principles(await company.build())
    assert "Samtliga leasingavtal" not in body
    assert "20.29" not in body
    assert "leasade tillgångar" in body

  async def test_keeps_the_blanket_operational_claim_for_owned_inventarier_on_1220(self, company: ReportCompany) -> None:
    company.plant_rows(closing_row("1220", "Inventarier, verktyg och installationer", 180_000, 0))
    body = principles(await company.build())
    assert "Samtliga leasingavtal redovisas som operationella" in body
    assert "K3 punkt 20.29" in body

  @pytest.mark.parametrize(
    "row",
    [
      pytest.param(closing_row("1269", "Ack. avskrivningar på datorer", 0, 40_000), id="owned datorer on 1269"),
      # closing_debit and closing_credit are sums per side, not a net: nothing is left of a lease disposed of in the year.
      pytest.param(closing_row("1217", "Finansiellt leasade maskiner", 180_000, 180_000), id="a lease disposed of during the year"),
      pytest.param(closing_row("1217", "Finansiellt leasade maskiner", 0, 0), id="a zero-balance lease account"),
      pytest.param(closing_row("1720", "Förutbetalda leasingavgifter", 24_000, 0), id="förutbetalda leasingavgifter on 1720"),
    ],
  )
  async def test_is_no_leased_asset(self, company: ReportCompany, row: dict[str, Any]) -> None:
    company.plant_rows(row)
    body = principles(await company.build())
    assert "Samtliga leasingavtal redovisas som operationella" in body
    assert "Balansräkningen innehåller leasade tillgångar" not in body

  async def test_emits_an_eventualforpliktelser_note(self, company: ReportCompany) -> None:
    assert note(await company.build(), "Eventualförpliktelser")

  async def test_leaves_vasentliga_handelser_efter_balansdagen_to_the_disclosure_matrix(self, company: ReportCompany) -> None:
    assert note(await company.build(), "Väsentliga händelser efter balansdagen") is None

  async def test_never_queries_depreciation_schedules_when_the_register_is_empty(self, company: ReportCompany, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_args: Any) -> None:
      raise AssertionError("depreciation_schedules read")

    monkeypatch.setattr(repository, "posted_schedules", refuse)
    await company.build()

  async def test_drops_the_old_warning_that_the_k3_notes_need_manual_augmentation(self, company: ReportCompany) -> None:
    assert not any("finns ännu inte i mallen och behöver kompletteras manuellt" in warning for warning in (await company.build())["warnings"])


class TestTheAktiekapitalNote:
  @FRAMEWORKS
  async def test_derives_kvotvarde(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str) -> None:
    company = await make_report_company(session, monkeypatch, framework, aktiekapital=25_000, antal_aktier=500)
    body = note(await company.build(), "Aktiekapital")["body"]
    # 25 000 kr / 500 aktier (ABL 1 kap 6 §).
    assert "Antal aktier: 500." in body
    assert "Kvotvärde per aktie: 50 kr." in body

  async def test_k3_warns_instead_when_settings_are_empty(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    data = await (await make_report_company(session, monkeypatch, "k3")).build()
    assert note(data, "Aktiekapital") is None
    # ÅRL 5 kap. 34 § binds a större företag only: the note is voluntary for a mindre one.
    (warning,) = [warning for warning in data["warnings"] if warning.startswith("Aktiekapitalnoten utelämnas")]
    assert "För ett mindre företag är noten frivillig" in warning
    assert "ÅRL 5 kap. 34 §" in warning

  @pytest.mark.parametrize(("framework", "warning"), [("k2", "Aktiekapitalnoten saknas"), ("k3", "Aktiekapitalnoten utelämnas")])
  async def test_treats_a_partial_pair_as_missing(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str, warning: str) -> None:
    # company_settings_share_capital_pair refuses such a row, so it is planted on what the repository read.
    company = await make_report_company(session, monkeypatch, framework, aktiekapital=25_000, antal_aktier=500)
    facts = replace(await company_facts_repository.company_facts(session, company.company_id), antal_aktier=None)

    async def company_facts(*_args: Any) -> company_facts_repository.CompanyFacts:
      return facts

    monkeypatch.setattr(company_facts_repository, "company_facts", company_facts)
    data = await company.build()
    assert note(data, "Aktiekapital") is None
    assert any(text.startswith(warning) for text in data["warnings"])


class TestNoteOverrides:
  async def test_k3_replaces_note_1_with_the_user_text_and_keeps_the_generated_text_for_reset(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await make_report_company(session, monkeypatch, "k3")
    await company.write_narrative(note_overrides={"redovisningsprinciper": "Egen principtext."})
    (entry,) = [entry for entry in (await company.build())["noter"] if entry.get("key") == "redovisningsprinciper"]
    assert (entry["number"], entry["body"]) == (1, "Egen principtext.")
    assert "BFNAR 2012:1" in entry["generated_body"]

  async def test_k3_a_text_for_the_events_after_note_from_before_the_matrix_stands_as_its_answer(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await make_report_company(session, monkeypatch, "k3")
    await company.write_narrative(note_overrides={"vasentliga_handelser_efter_balansdagen": "Bolaget sålde sin fastighet i mars."})
    data = await company.build()
    assert data["disclosures"]["disclosure_answers"]["not.handelser_efter_balansdagen"] == {"applies": True, "text": "Bolaget sålde sin fastighet i mars."}

  async def test_k3_ignores_unknown_keys_stored_in_the_column(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k3")
    await company.write_narrative(note_overrides={"medelantal_anstallda": "Tio."})
    assert note(await company.build(), "Medelantal anställda")["body"] != "Tio."

  async def test_k2_overrides_are_not_applied(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k2")
    await company.write_narrative(note_overrides={"redovisningsprinciper": "Egen principtext."})
    entry = (await company.build())["noter"][0]
    assert "BFNAR 2016:10" in entry["body"]
    assert "key" not in entry

  async def test_carries_the_cash_flow_omission_choice_without_deciding_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k3")
    await company.write_narrative(omit_kassaflodesanalys=True)
    data = await company.build()
    assert data["disclosures"]["omit_kassaflodesanalys"] is True
    assert "kassaflodesanalys" in data


class TestK2:
  @pytest_asyncio.fixture
  async def company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
    return await make_report_company(session, monkeypatch, "k2")

  async def test_keeps_tax_and_appropriations_in_the_statutory_pre_closing_balance_and_reuses_the_years_mapping(self, company: ReportCompany) -> None:
    data = await company.build()
    assert company.trial_balance_calls == [("2025", "include"), ("2025", "exclude-final")]
    assert [row["year"] for row in data["forvaltningsberattelse"]["flerarsoversikt"]] == ["2025"]

  async def test_records_the_framework(self, company: ReportCompany) -> None:
    assert (await company.build())["accounting_framework"] == "k2"

  async def test_omits_the_kassaflodesanalys_and_never_generates_one(self, company: ReportCompany) -> None:
    assert "kassaflodesanalys" not in await company.build()
    assert company.cash_flow_calls == 0

  async def test_carries_the_same_equity_specification(self, company: ReportCompany) -> None:
    data = await company.build()
    assert "equity_changes_statement" not in data
    (equity,) = [row for row in data["balansrakning"]["equity_liabilities"] if row.get("semantic_key") == "balance_sheet_equity_total"]
    assert data["equity_specification"]["current"]["totals"]["closing"] == equity["current"]
    # A K2 report says it prints the K2 taxonomy's row labels, so the PDF of a version locked before them can tell.
    assert data["equity_specification"]["row_labels"] == "k2"

  async def test_emits_the_k2_style_redovisningsprinciper_note(self, company: ReportCompany) -> None:
    assert "BFNAR 2016:10" in principles(await company.build())


class TestK3BalanceSheetPosts:
  async def test_shows_the_deferred_tax_liability_as_a_post_of_its_own_with_the_totals_unchanged(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    k3, k2 = [(await (await make_report_company(session, monkeypatch, framework)).build())["balansrakning"] for framework in ("k3", "k2")]

    def printed(sheet: Any) -> dict[str, Any]:
      return {row["label"]: row["current"] for row in sheet["equity_liabilities"]}

    assert printed(k3)["Avsättningar för uppskjutna skatter"] == 70_600
    assert "Övriga avsättningar" not in printed(k3)
    assert "Uppskjuten skatteskuld" not in printed(k2)
    assert printed(k2)["Övriga avsättningar"] == 70_600
    assert k3["total_equity_liabilities"] == k2["total_equity_liabilities"]
    assert printed(k3)["Summa avsättningar"] == printed(k2)["Summa avsättningar"]


class TestFrameworkPerRakenskapsar:
  async def test_builds_the_year_under_its_own_framework_not_the_company_default(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k3")
    await company.set_framework("k2")
    data = await company.build()
    assert data["accounting_framework"] == "k2"
    assert "kassaflodesanalys" not in data

  async def test_states_the_reasons_for_a_switch_from_k3_to_k2_in_the_principles_note(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k2")
    await company.set_framework("k2", change_reason="Verksamheten har minskat och bolaget är ett mindre företag.")
    body = principles(await company.build())
    assert "BFNAR 2016:10" in body
    assert "Byte av regelverk" in body
    assert "Verksamheten har minskat och bolaget är ett mindre företag." in body

  async def test_leaves_the_k2_principles_note_unchanged_without_a_switch(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    elected, default = [await make_report_company(session, monkeypatch, "k2") for _ in range(2)]
    await elected.set_framework("k2")
    # Both companies plant through the same patches, so only the second's planted rows are read.
    monkeypatch.setattr("api.reports.service.generate_trial_balance", _no_rows)
    assert (await elected.build())["noter"][0] == (await default.build())["noter"][0]


async def _no_rows(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
  return {"rows": []}


class TestPriorPeriodTrialBalances:
  async def test_fetches_each_prior_period_pair_exactly_once(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k2", years=FOUR_YEARS)
    await company.build()
    assert sorted(company.trial_balance_calls) == [(year, entry) for year in FOUR_YEARS for entry in ("exclude-final", "include")]

  async def test_k3_reuses_the_years_trial_balance_and_keeps_the_output_identical(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await make_report_company(session, monkeypatch, "k3", years=FOUR_YEARS)
    data = await company.build()
    assert [entry for year, entry in company.trial_balance_calls if year == "2025"] == ["include", "exclude-final"]
    assert data["forvaltningsberattelse"]["flerarsoversikt"] == MULTI_YEAR["flerarsoversikt"]
    assert data["noter"] == MULTI_YEAR["noter"]
    assert data["warnings"] == MULTI_YEAR["warnings"]


class TestMedelantalMissingVsZero:
  """Feedback seq 366434."""

  SALARY = {**tb_row("7210", "Löner till tjänstemän"), "period_debit": 480_000, "period_credit": 480_000, "closing_debit": 480_000, "closing_credit": 480_000}

  @FRAMEWORKS
  async def test_salary_posted_without_employees_or_override_says_the_figure_is_missing(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await make_report_company(session, monkeypatch, framework)
    company.plant_rows(self.SALARY)
    data = await company.build()
    assert note(data, "Medelantal anställda")["body"] == (
      "Uppgift om medelantal anställda saknas: ange antalet under Årsredovisning (not Medelantal anställda)."
    )
    assert any("7000-7399" in warning and "Medelantal anställda" in warning for warning in data["warnings"])

  @FRAMEWORKS
  async def test_an_explicit_override_of_0_next_to_posted_salary_is_the_users_statement(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    company = await make_report_company(session, monkeypatch, framework)
    company.plant_rows(self.SALARY)
    await company.write_narrative(medelantal_anstallda_override=0)
    data = await company.build()
    assert note(data, "Medelantal anställda")["body"] == "Bolaget har inte haft några anställda under räkenskapsåret."
    assert not any("Medelantal anställda" in warning for warning in data["warnings"])

  @FRAMEWORKS
  async def test_no_salary_posted_and_no_employees_reads_inga_anstallda_without_a_warning(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str
  ) -> None:
    data = await (await make_report_company(session, monkeypatch, framework)).build()
    assert note(data, "Medelantal anställda")["body"] == "Bolaget har inte haft några anställda under räkenskapsåret."
    assert not any("Medelantal anställda" in warning for warning in data["warnings"])

  async def test_resolve_medelantal_note_reads_period_activity_on_7000_to_7399_only(self) -> None:
    def resolved(medelantal: int, *rows: tuple[str, int]) -> Any:
      return resolve_medelantal_note(medelantal=medelantal, has_override=False, tb_full_rows=[tb_row(account, account, debit=debit) for account, debit in rows])

    missing = resolved(0, ("7010", 100))
    assert "saknas" in missing.body
    assert "7000-7399" in missing.warning
    # 7510 (arbetsgivaravgifter) alone, or a 7xxx row with no activity, is not salary.
    assert resolved(0, ("7510", 100)).warning is None
    assert resolved(0, ("7210", 0)).warning is None
    assert resolved(2).body == "Under räkenskapsåret har medeltalet anställda uppgått till 2."


async def test_a_period_of_another_company_is_not_found(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  mine, other = [await make_report_company(session, monkeypatch) for _ in range(2)]
  mine.periods = other.periods
  with pytest.raises(LookupError, match="Fiscal period not found"):
    await mine.build()
