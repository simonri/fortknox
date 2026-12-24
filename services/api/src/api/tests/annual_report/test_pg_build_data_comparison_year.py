"""src/lib/bokslut/arsredovisning/__tests__/arsredovisning-k3.test.ts, the comparison year: one without bookkeeping, one never
closed in the books, and one that came in as an SIE balance file."""

import hashlib
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.annual_report.trial_balance import TrialBalancePair
from api.models.import_export import SieImport
from api.tests.annual_report.report_company import STANDARD_ROWS, ReportCompany, make_report_company, tb_row, warnings_starting
from api.tests.annual_report.trial_balance_years import CURRENT, PREVIOUS
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TWO_YEARS = {"2024": ("2024-01-01", "2024-12-31"), "2025": ("2025-01-01", "2025-12-31")}


def equity_row(data: Any, key: str) -> tuple[Any, Any]:
  (row,) = [row for row in data["balansrakning"]["equity_liabilities"] if row.get("semantic_key") == key]
  return row["current"], row["previous"]


def result_row(data: Any) -> tuple[Any, Any]:
  (row,) = [row for row in data["resultatrakning"] if row.get("semantic_key") == "income_statement_result"]
  return row["current"], row["previous"]


class TestWithoutBookkeeping:
  """Done in another system, klarmarkerad here. ÅRL 3 kap. 5 § requires the prior year's amount per post, so the report must say
  why the column reads 0 kr and where the fix lives."""

  YEARS = {"Räkenskapsår 2024/2025": ("2024-06-03", "2025-08-31"), "Räkenskapsår 2025/2026": ("2025-09-01", "2026-08-31")}

  @pytest_asyncio.fixture
  async def company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
    return await make_report_company(session, monkeypatch, years=self.YEARS)

  async def test_warns_when_the_previous_year_has_no_entries_at_all(self, company: ReportCompany) -> None:
    company.trial_balance = lambda year, _closing_entry: [] if year == "Räkenskapsår 2024/2025" else STANDARD_ROWS
    data = await company.build("Räkenskapsår 2025/2026")
    (warning,) = warnings_starting(data, "Föregående räkenskapsår")
    assert "Räkenskapsår 2024/2025" in warning
    assert "saknar bokföring i Fortknox" in warning
    assert "Inställningar > Bokföring > Räkenskapsår" in warning
    # The comparison year is still there: the column reads 0 kr, not "none".
    assert data["previous_period"]["name"] == "Räkenskapsår 2024/2025"

  async def test_stays_silent_when_the_previous_year_carries_balances(self, company: ReportCompany) -> None:
    assert warnings_starting(await company.build("Räkenskapsår 2025/2026"), "Föregående räkenskapsår") == []

  async def test_a_trial_balance_that_cannot_be_built_leaves_the_report_without_a_comparison_year(self, company: ReportCompany) -> None:
    def trial_balance(year: str, _closing_entry: str) -> list[dict[str, Any]]:
      if year == "Räkenskapsår 2024/2025":
        raise RuntimeError("no IB continuity")
      return STANDARD_ROWS

    company.trial_balance = trial_balance
    data = await company.build("Räkenskapsår 2025/2026")
    assert data["previous_period"] is None
    assert len(warnings_starting(data, "Jämförelsesiffror kunde inte hämtas för föregående räkenskapsår")) == 1
    assert data["forvaltningsberattelse"]["flerarsoversikt"][0] == {
      "year": "Räkenskapsår 2024/2025",
      "net_revenue": 0,
      "result_after_financial": 0,
      "soliditet_pct": None,
    }


class TestNeverClosedInTheBooks:
  """crm#1080: 2024 came in without its closing entry, its 40 000 kr result still on the result accounts and 2099 empty. 2025 is
  closed here. Every consumer reads the one mapping, so the statements, the flerårsöversikt and the equity statement agree."""

  # Equity at each year's start: 2025 opened with the 2024 result on 2099, as the other system's IB left it.
  EQUITY_OPENING = {"2024": {"2081": 25_000, "2091": 60_000}, "2025": {"2081": 25_000, "2091": 60_000, "2099": 40_000}}

  async def _company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, framework: str = "k2") -> ReportCompany:
    company = await make_report_company(session, monkeypatch, framework, years=TWO_YEARS)

    def trial_balance(year: str, closing_entry: str) -> list[dict[str, Any]]:
      pair = TrialBalancePair(PREVIOUS.pre_closing, PREVIOUS.pre_closing) if year == "2024" else CURRENT
      rows = pair.full if closing_entry == "include" else pair.pre_closing
      return [{**tb_row(row["account_number"], ""), **row, "opening_credit": self.EQUITY_OPENING[year].get(row["account_number"], 0)} for row in rows]

    company.trial_balance = trial_balance
    return company

  async def test_k2_the_comparison_column_shows_the_result_and_balances_with_one_notice(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    data = await (await self._company(session, monkeypatch)).build()
    sheet = data["balansrakning"]
    assert (sheet["total_assets_previous"], sheet["total_equity_liabilities_previous"]) == (253_000, 253_000)
    assert equity_row(data, "balance_sheet_current_year_result") == (120_000, 40_000)
    assert equity_row(data, "balance_sheet_equity_total") == (245_000, 125_000)
    assert result_row(data) == (120_000, 40_000)
    assert [warning for warning in data["warnings"] if "ämförelse" in warning] == [
      "Jämförelseåret avslutades aldrig i bokföringen: årets resultat (40000 kr) står kvar på resultatkontona. "
      + "Årets resultat i jämförelseårets balansräkning är därför hämtat från resultaträkningen. "
      + "Stäm av jämförelsetalen mot föregående års fastställda årsredovisning."
    ]
    # The current year is as booked: nothing to demand, nothing derived.
    assert (sheet["total_assets"], sheet["total_equity_liabilities"]) == (380_000, 380_000)
    assert warnings_starting(data, "Årets resultat enligt") == []

  async def test_k2_the_flerarsoversikt_computes_soliditet_for_that_year_on_the_same_equity(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    data = await (await self._company(session, monkeypatch)).build()
    # 2024: (125 000 eget kapital + 79,4 % of 30 000 periodiseringsfond) / 253 000. On the booked equity (85 000) it read 43,0 %.
    assert data["forvaltningsberattelse"]["flerarsoversikt"] == [
      {"year": "2024", "net_revenue": 500_000, "result_after_financial": 60_000, "soliditet_pct": Decimal("58.8")},
      {"year": "2025", "net_revenue": 1_000_000, "result_after_financial": 151_340, "soliditet_pct": Decimal("72.8")},
    ]

  async def test_k3_the_equity_specification_opens_on_the_derived_equity_and_reads_the_year_from_its_verifikat(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company = await self._company(session, monkeypatch, "k3")
    await company.post(1, "2025-01-01", ("2099", 40_000, 0), ("2091", 0, 40_000), description="Resultatdisposition", source_type="result_appropriation")
    await company.post(99, "2025-12-31", ("8999", 120_000, 0), ("2099", 0, 120_000), description="Årets resultat", source_type="year_end")
    specification = (await company.build())["equity_specification"]

    # Read as booked the opening was 85 000 and the old statement printed the gap as a nyemission that never took place.
    current = specification["current"]
    assert [(post["concept"], post["opening"], post["movements"], post["closing"]) for post in current["posts"]] == [
      ("Aktiekapital", 25_000, {}, 25_000),
      ("BalanseratResultat", 60_000, {"resultatdisposition": 40_000}, 100_000),
      ("AretsResultatEgetKapital", 40_000, {"resultatdisposition": -40_000, "arets_resultat": 120_000}, 120_000),
    ]
    assert (current["totals"]["opening"], current["totals"]["closing"]) == (125_000, 245_000)
    # 2024 was never closed here: its result is the derived one.
    assert specification["previous"]["derived"] is True
    assert specification["previous"]["totals"]["movements"] == {"arets_resultat": 40_000}
    assert specification["integrity_issues"] == []


class TestFromAnSieBalanceFile:
  """2024 came in as a Fortnox saldofil: #IB, #UB and #RES, no #VER. The books hold its ingående balans and nothing else, so
  read from the books the comparison column would end where 2024 began. The file holds the same year as PREVIOUS."""

  PATH = "co1/sie-jobs/saldo.se"
  HASH = hashlib.sha256(PATH.encode()).hexdigest()
  OPENING = {"1910": 85_000, "2081": -25_000, "2091": -60_000}
  CLOSING = {
    "1220": 80_000,
    "1229": -12_000,
    "1910": 185_000,
    "2081": -25_000,
    "2091": -60_000,
    "2110": -30_000,
    "2440": -25_000,
    "2510": -15_000,
    "2610": -8_000,
    "2941": -50_000,
  }
  RESULT = {"3010": -500_000, "4310": 200_000, "5010": 80_000, "7010": 150_000, "7832": 8_000, "8410": 2_000, "8910": 20_000}

  @classmethod
  def _parsed(cls) -> dict[str, Any]:
    """What parse_sie_file gives for the file."""

    def balances(amounts: dict[str, int]) -> list[dict[str, Any]]:
      return [{"yearIndex": 0, "account": account, "amount": Decimal(amount)} for account, amount in amounts.items()]

    return {
      "vouchers": [],
      "accounts": [{"number": account, "name": account} for account in [*cls.CLOSING, *cls.RESULT]],
      "openingBalances": balances(cls.OPENING),
      "closingBalances": balances(cls.CLOSING),
      "resultBalances": balances(cls.RESULT),
      "stats": {"fiscalYearStart": "2024-01-01", "fiscalYearEnd": "2024-12-31"},
    }

  @pytest_asyncio.fixture
  async def company(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> ReportCompany:
    company = await make_report_company(session, monkeypatch, years=TWO_YEARS)
    # The year's books: the import's ingående balans, no activity.
    ib_only = [tb_row("1930", "Bank", opening=85_000), tb_row("2081", "Aktiekapital", opening=-25_000), tb_row("2091", "Balanserad vinst", opening=-60_000)]
    company.plant_pairs({"2024": TrialBalancePair(ib_only, ib_only), "2025": CURRENT})
    return company

  async def _import(self, company: ReportCompany, file_hash: str = HASH) -> None:
    mappings = [
      {
        "sourceAccount": account,
        "sourceName": account,
        # The import moved the file's bank account.
        "targetAccount": "1930" if account == "1910" else account,
        "targetName": account,
        "confidence": 1,
        "matchType": "exact",
        "isOverride": False,
      }
      for account in [*self.CLOSING, *self.RESULT]
    ]
    company.session.add(
      SieImport(
        company_id=company.company_id,
        user_id=company.user_id,
        fiscal_period_id=company.periods["2024"],
        filename="saldo-2024.se",
        sie_type=4,
        fiscal_year_start=date(2024, 1, 1),
        fiscal_year_end=date(2024, 12, 31),
        status="completed",
        job_state="completed",
        job_phase="finalize",
        job_kind="import",
        # The import's own ingående balans verifikat.
        transactions_count=1,
        file_storage_path=self.PATH,
        file_hash=file_hash,
        manifest={"input": {"sourceHash": file_hash, "mappings": mappings}},
      )
    )
    await company.session.flush()

  async def test_reads_the_comparison_column_from_the_files_closing_balances_and_result_and_says_so(self, company: ReportCompany) -> None:
    await self._import(company)
    company.sie_files[self.PATH] = self._parsed()
    data = await company.build()
    assert data["balansrakning"]["total_assets_previous"] == 253_000
    assert data["balansrakning"]["total_equity_liabilities_previous"] == 253_000
    assert equity_row(data, "balance_sheet_current_year_result")[1] == 40_000
    assert equity_row(data, "balance_sheet_equity_total")[1] == 125_000
    assert result_row(data) == (120_000, 40_000)
    assert (
      "Räkenskapsåret 2024 har bara ingående balanser i Fortknox, så dess belopp är hämtade ur den importerade SIE-filens utgående balanser "
      + "och resultat (saldo-2024.se). Stäm av jämförelsesiffrorna mot föregående års fastställda årsredovisning."
      in data["warnings"]
    )

  async def test_keeps_the_books_when_the_year_has_no_balance_file_import_in_place(self, company: ReportCompany) -> None:
    data = await company.build()
    assert data["balansrakning"]["total_assets_previous"] == 85_000
    assert not any("SIE-filen" in warning for warning in data["warnings"])

  async def test_blocks_the_report_when_the_archived_file_cannot_be_read(self, company: ReportCompany) -> None:
    await self._import(company)
    assert (
      "Den importerade SIE-filen för räkenskapsåret 2024 (saldo-2024.se) kunde inte läsas, så årets jämförelsesiffror kan inte tas fram. "
      + "Försök igen, och kontakta supporten om felet kvarstår."
      in (await company.build())["errors"]
    )

  async def test_says_why_when_the_years_import_cannot_give_its_figures(self, company: ReportCompany) -> None:
    # The books open on another bank balance than the file.
    await self._import(company)
    parsed = self._parsed()
    parsed["openingBalances"][0]["amount"] = Decimal(84_000)
    company.sie_files[self.PATH] = parsed
    data = await company.build()
    assert data["balansrakning"]["total_assets_previous"] == 85_000
    assert "errors" not in data
    (warning,) = warnings_starting(data, "Räkenskapsåret 2024 har bara ingående balanser i Fortknox")
    assert warning.endswith(
      "så dess belopp visar årets ingående balanser och ett resultat på 0 kr. Den importerade SIE-filen (saldo-2024.se) kan inte användas "
      + "i stället: årets ingående balans på konto 1930 i Fortknox är en annan än filens. "
      + "Bokför året eller importera det med verifikationer innan årsredovisningen lämnas in."
    )

  async def test_says_why_when_two_imports_are_in_place(self, company: ReportCompany) -> None:
    await self._import(company)
    await self._import(company, "0" * 64)
    data = await company.build()
    assert data["balansrakning"]["total_assets_previous"] == 85_000
    assert "errors" not in data
    assert (
      "Räkenskapsåret 2024 har bara ingående balanser i Fortknox, så dess belopp visar årets ingående balanser och ett resultat på 0 kr. "
      + "Den importerade SIE-filen (saldo-2024.se, saldo-2024.se) kan inte användas i stället: flera importer ligger kvar för året. "
      + "Bokför året eller importera det med verifikationer innan årsredovisningen lämnas in."
      in data["warnings"]
    )
