"""The canonical årsredovisning over three years of books in Postgres: Accounted's annual-report-reuse.test.ts (the model, the iXBRL
input and the balance sheet against its snapshot), open-year-preview.test.ts (a year whose result is not closed yet, the framework's
source, the aktiebok against the share count) and annual-report-forening.test.ts (an ekonomisk förening's equity table in every year
and in both documents). They wait for the modules that own the trial balance, the iXBRL input and the aktiebok."""

import json
import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import pytest
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.multi_year_overview import calculate_soliditet
from api.annual_report.trial_balance import TrialBalancePair
from api.closing import service as closing
from api.money import js_math_round
from api.reports import service as reports
from api.tests.annual_report.conftest import SetFlags
from api.tests.closing.pg_books import BooksCompany, seed_report_books
from api.tests.fixtures.pg import scalar
from api.tests.fixtures.report_books import BooksForm, LedgerRow, report_books
from api.tests.parity.conftest import parity_diff
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

TODAY = "2026-02-01"
GENERATED_AT = "2026-02-01T10:00:00.000Z"

needs_trial_balance = pytest.mark.needs_stub("api.reports.service.generate_trial_balance")
needs_ixbrl_input = pytest.mark.needs_stub("api.closing.service.build_ixbrl_input")
needs_share_register = pytest.mark.needs_stub("api.corporate.service.load_share_capital_reconciliation")

type Books = dict[str, list[LedgerRow]]


@pytest.fixture(autouse=True)
def _flags_off(set_flags: SetFlags) -> None:
  """Accounted's tests run without the release flags."""


def before_close(books: Books) -> Books:
  """The books before the 2025 close: no resultatavslut, no closing_entry_id."""
  (closing_id,) = [period["closing_entry_id"] for period in books["fiscal_periods"] if period["id"] == "fp-2025"]
  assert closing_id
  return {
    **books,
    "fiscal_periods": [{**period, "closing_entry_id": None} if period["id"] == "fp-2025" else period for period in books["fiscal_periods"]],
    "journal_entries": [entry for entry in books["journal_entries"] if entry["id"] != closing_id],
    "journal_entry_lines": [line for line in books["journal_entry_lines"] if line["journal_entry_id"] != closing_id],
  }


async def build(session: AsyncSession, company: BooksCompany, *, stage: Literal["draft", "signing"] = "draft", include_ixbrl: bool = False) -> Any:
  session.expire_all()
  return await closing.build_canonical_annual_report(
    session, company.company_id, str(company.ids["fp-2025"]), stage=stage, include_ixbrl=include_ixbrl, generated_at=GENERATED_AT, today_iso=TODAY
  )


def codes(model: Any) -> list[str]:
  return [issue["code"] for issue in model["validation"]["issues"]]


def issue(model: Any, code: str) -> Any:
  return next(each for each in model["validation"]["issues"] if each["code"] == code)


async def _books_without_framework_records(session: AsyncSession, form: BooksForm) -> BooksCompany:
  """Accounted's fake ledger holds no fiscal_period_frameworks rows; the database gives every new fiscal period one."""
  company = await seed_report_books(session, report_books(form))
  await session.execute(text("DELETE FROM fiscal_period_frameworks WHERE company_id = :c"), {"c": company.company_id})
  return company


class TestAYearNotClosedYet:
  @needs_trial_balance
  async def test_shows_the_statements_the_close_books_and_no_false_balance_errors(self, session: AsyncSession) -> None:
    closed = (await build(session, await seed_report_books(session, report_books("aktiebolag"))))["report"]
    model = await build(session, await seed_report_books(session, before_close(report_books("aktiebolag"))))
    report = model["report"]

    assert report["resultatrakning"] == closed["resultatrakning"]
    assert report["balansrakning"] == closed["balansrakning"]
    assert report["balansrakning"]["total_assets"] == report["balansrakning"]["total_equity_liabilities"]
    amounts = [each["forvaltningsberattelse"]["resultatdisposition_amounts"] for each in (report, closed)]
    assert amounts[0] == amounts[1]
    assert report["equity_specification"]["current"]["totals"] == closed["equity_specification"]["current"]["totals"]
    assert report["equity_specification"]["integrity_issues"] == []

    assert not {"AR-BALANCE-MISMATCH", "AR-RESULT-MISMATCH", "AR-EQUITY-SPECIFICATION-MISMATCH"} & set(codes(model))
    not_closed = issue(model, "AR-YEAR-NOT-CLOSED")
    assert not_closed["severity"] == "warning"
    # Honest about what the close and the bokslut entries still change.
    for said in ("preliminära", "bokslutstransaktioner som inte är bokförda", "utländsk valuta"):
      assert said in not_closed["message"]
    # Exact in öre; the statements show it in whole kronor.
    (result,) = [row["current"] for row in report["resultatrakning"] if row.get("semantic_key") == "income_statement_result"]
    assert js_math_round(report["result_pending_close"]["result"]) == result

  @needs_ixbrl_input
  async def test_its_two_documents_still_agree(self, session: AsyncSession) -> None:
    model = await build(session, await seed_report_books(session, before_close(report_books("aktiebolag"))), include_ixbrl=True)
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in codes(model)

  @needs_trial_balance
  async def test_cannot_be_locked_for_signing_until_the_close_is_booked(self, session: AsyncSession) -> None:
    model = await build(session, await seed_report_books(session, before_close(report_books("aktiebolag"))), stage="signing")
    assert issue(model, "AR-YEAR-NOT-CLOSED")["severity"] == "error"
    assert model["validation"]["ok"] is False

  @needs_ixbrl_input
  async def test_cannot_be_filed_the_ixbrl_preflight_still_says_the_result_is_not_booked(self, session: AsyncSession) -> None:
    open_year = await build(session, await seed_report_books(session, before_close(report_books("aktiebolag"))), include_ixbrl=True)
    closed = await build(session, await seed_report_books(session, report_books("aktiebolag")), include_ixbrl=True)
    errors = [[each["code"] for each in closing.run_preflight_checks(model["ixbrl"], TODAY)["errors"]] for model in (open_year, closed)]
    assert "ACC-2099" in errors[0]
    assert "ACC-2099" not in errors[1]
    assert "year_not_closed" not in closed["ixbrl"]

  @needs_trial_balance
  async def test_reads_a_closed_year_as_booked_nothing_derived_nothing_said(self, session: AsyncSession) -> None:
    model = await build(session, await seed_report_books(session, report_books("aktiebolag")))
    assert "result_pending_close" not in model["report"]
    assert "AR-YEAR-NOT-CLOSED" not in codes(model)


class TestTheFrameworkTheReportIsBuiltUnder:
  @needs_trial_balance
  async def test_a_company_default_is_not_a_confirmed_choice_for_the_year(self, session: AsyncSession) -> None:
    model = await build(session, await _books_without_framework_records(session, "aktiebolag"))
    assert model["report"]["accounting_framework"] == "k2"
    assert (model["framework_source"], model["framework_confirmed"]) == ("company_fallback", False)

  @needs_trial_balance
  async def test_an_election_for_the_year_is(self, session: AsyncSession) -> None:
    company = await seed_report_books(session, report_books("aktiebolag"))
    await session.execute(
      text("UPDATE fiscal_period_frameworks SET framework = 'k2', source = 'election', decided_at = now() WHERE fiscal_period_id = :p"),
      {"p": company.ids["fp-2025"]},
    )
    model = await build(session, company)
    assert (model["framework_source"], model["framework_confirmed"]) == ("election", True)


class TestTheAktiekapitalNoteAgainstTheAktiebok:
  MISMATCH = "AR-SHARE-COUNT-REGISTER-MISMATCH"

  async def _model(self, session: AsyncSession, shares: int | None) -> Any:
    """An aktiebok whose shares were all issued at the formation; the settings say 250, and so does the note."""
    company = await seed_report_books(session, report_books("aktiebolag"))
    if shares is not None:
      owner = {"c": company.company_id, "u": company.user_id}
      party_id = await scalar(session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Karl') RETURNING id", **owner)
      class_id = await scalar(session, "INSERT INTO share_classes (company_id, code) VALUES (:c, 'A') RETURNING id", c=company.company_id)
      await session.execute(
        text("""
          INSERT INTO share_register_events (company_id, event_date, kind, created_by, share_class_id, to_party_id, range_start, range_end)
          VALUES (:c, :day, 'bildande', :u, :class_id, :party_id, 1, :shares)
        """),
        {**owner, "day": date(2020, 1, 10), "class_id": class_id, "party_id": party_id, "shares": shares},
      )
    return await build(session, company)

  @needs_share_register
  async def test_warns_when_the_settings_and_the_aktiebok_disagree(self, session: AsyncSession) -> None:
    mismatch = issue(await self._model(session, 500), self.MISMATCH)
    assert mismatch["severity"] == "warning"
    assert "(250)" in mismatch["message"]
    assert "(500)" in mismatch["message"]

  @needs_share_register
  async def test_says_nothing_when_they_agree(self, session: AsyncSession) -> None:
    assert self.MISMATCH not in codes(await self._model(session, 250))

  @needs_trial_balance
  async def test_says_nothing_when_no_aktiebok_is_kept_here(self, session: AsyncSession) -> None:
    assert self.MISMATCH not in codes(await self._model(session, None))


class TestAnEkonomiskForening:
  @staticmethod
  def _books_with_aktiekapital() -> Books:
    """1 000 kr left on 2081 Aktiekapital in every year's IB: an account a förening cannot have (EFL 1 kap.), so its table leaves it
    outside eget kapital, and the aktiebolag table counts it in."""
    books = report_books("ekonomisk_forening")
    for period in books["fiscal_periods"]:
      opening_id = period["opening_balance_entry_id"]
      (bank,) = [line for line in books["journal_entry_lines"] if line["journal_entry_id"] == opening_id and line["account_number"] == "1930"]
      bank["debit_amount"] += 1000
      books["journal_entry_lines"].append(
        {
          **bank,
          "id": f"jl-ib-{period['name']}-99",
          "account_number": "2081",
          "debit_amount": Decimal(0),
          "credit_amount": Decimal(1000),
          "line_description": None,
        }
      )
    return books

  @needs_trial_balance
  async def test_prints_medlemsinsatser_and_forlagsinsatser_and_no_aktiekapital(self, session: AsyncSession) -> None:
    model = await build(session, await seed_report_books(session, report_books("ekonomisk_forening")))
    labels = {row["label"] for row in model["report"]["balansrakning"]["equity_liabilities"]}
    assert {"Medlemsinsatser", "Förlagsinsatser"} <= labels
    assert "Aktiekapital" not in labels

  @needs_ixbrl_input
  async def test_versions_the_ixbrl_input_carries_the_same_forening_statements_as_the_pdf(self, session: AsyncSession) -> None:
    model = await build(session, await seed_report_books(session, report_books("ekonomisk_forening")), include_ixbrl=True)
    # The statement integrity errors that refuse a version (version-service.ts).
    assert "AR-IXBRL-STATEMENT-MISMATCH" not in codes(model)
    br = model["ixbrl"]["br"]
    amounts = {concept: (br[concept].current, br[concept].previous) for concept in ("Medlemsinsatser", "Forlagsinsatser", "Reservfond")}
    assert amounts == {"Medlemsinsatser": (20_000, 20_000), "Forlagsinsatser": (5_000, 5_000), "Reservfond": (0, 0)}
    assert "Aktiekapital" not in br
    assert not any("redovisas under Reservfond" in warning for warning in model["ixbrl"]["warnings"])

  @needs_trial_balance
  async def test_computes_every_flerarsoversikt_year_on_the_forening_equity_table(self, session: AsyncSession) -> None:
    company = await seed_report_books(session, self._books_with_aktiekapital())
    rows = {row["year"]: row for row in (await build(session, company))["report"]["forvaltningsberattelse"]["flerarsoversikt"]}
    for year in ("2023", "2024"):
      full, pre_closing = [
        (await reports.generate_trial_balance(session, company.company_id, str(company.ids[f"fp-{year}"]), closing_entry=closing_entry))["rows"]
        for closing_entry in ("include", "exclude-final")
      ]
      pair = TrialBalancePair(full, pre_closing)
      forening = calculate_soliditet(map_trial_balances_to_k2(pair, None, current_is_prior_year=True, legal_form="ekonomisk_forening"))
      # The fixture is built so the two tables disagree.
      assert forening != calculate_soliditet(map_trial_balances_to_k2(pair, None, current_is_prior_year=True))
      assert rows[year]["soliditet_pct"] == forening


_SNAPSHOT = Path(__file__).parent / "snapshots" / "annual_report_reuse.snap"
_STRING = re.compile(r'"((?:[^"]|"(?!,?\n|: ))*)"(?=,?\n|: )')


def _recorded(title: str) -> Any:
  """One value of the vitest snapshot, its pretty-format read as JSON: quotes and line breaks in a string are printed raw, and every
  entry ends with a comma."""
  body = _SNAPSHOT.read_text().split(f"exports[`{title} 1`] = `\n", 1)[1].split("\n`;\n", 1)[0] + "\n"
  strings: list[str] = []

  def keep(match: re.Match[str]) -> str:
    strings.append(match[1].replace("\\`", "`").replace("\\\\", "\\"))
    return f'"\x00{len(strings) - 1}"'.replace("\x00", "s:")

  body = re.sub(r",(\s*[}\]])", r"\1", _STRING.sub(keep, body)).replace(": undefined", ': "u:"')

  def restored(value: Any) -> Any:
    if isinstance(value, dict):
      return {restored(key): restored(item) for key, item in value.items() if item != "u:"}
    if isinstance(value, list):
      return [restored(item) for item in value]
    return strings[int(value[2:])] if isinstance(value, str) and value.startswith("s:") else value

  return restored(json.loads(body, parse_float=Decimal, parse_int=Decimal))


def _expected(title: str, company: BooksCompany) -> Any:
  """The recorded value with this company's ids and the product's name, and the iXBRL input's keys as the port spells them."""
  ids = {"co-books": str(company.company_id), **{key: str(value) for key, value in company.ids.items()}}

  def key(name: str) -> str:
    # A taxonomy concept starts with a capital and stays.
    return re.sub(r"(?<=[a-z0-9])([A-Z])", lambda match: f"_{match[1].lower()}", name) if name[:1].islower() else ids.get(name, name)

  def ported(value: Any) -> Any:
    if isinstance(value, Mapping):
      return {key(name): ported(item) for name, item in value.items()}
    if isinstance(value, list):
      return [ported(item) for item in value]
    return re.sub("Accounteds?", "Fortknox", ids.get(value, value)) if isinstance(value, str) else value

  return ported(_recorded(title))


@pytest.mark.parametrize("form", ["aktiebolag", "enskild_firma"])
class TestAnnualReportOverALedger:
  @needs_ixbrl_input
  async def test_builds_the_canonical_model_ixbrl_input_included_unchanged(self, session: AsyncSession, form: BooksForm) -> None:
    company = await _books_without_framework_records(session, form)
    model = await build(session, company, include_ixbrl=True)
    assert model["ixbrl"] is not None
    expected = _expected(f"annual report over a ledger: {form} > builds the canonical model, iXBRL input included, unchanged", company)
    assert parity_diff(model, expected, signed_zero=False) == []

  @needs_trial_balance
  async def test_builds_the_canonical_model_without_the_ixbrl_input_unchanged(self, session: AsyncSession, form: BooksForm) -> None:
    company = await _books_without_framework_records(session, form)
    expected = _expected(f"annual report over a ledger: {form} > builds the canonical model, iXBRL input included, unchanged", company)
    assert parity_diff(await build(session, company), {**expected, "ixbrl": None}, signed_zero=False) == []

  @needs_ixbrl_input
  async def test_builds_the_ixbrl_input_on_its_own_unchanged(self, session: AsyncSession, form: BooksForm) -> None:
    company = await seed_report_books(session, report_books(form))
    ixbrl = await closing.build_ixbrl_input(session, company.company_id, str(company.ids["fp-2025"]), today_iso=TODAY, signature_requests=[])
    expected = _expected(f"annual report over a ledger: {form} > builds the iXBRL input on its own (the file and preflight path) unchanged", company)
    assert parity_diff(ixbrl, expected, signed_zero=False) == []

  @pytest.mark.needs_stub("api.reports.service.generate_balance_sheet")
  async def test_builds_the_balance_sheet_of_every_year_unchanged(self, session: AsyncSession, form: BooksForm) -> None:
    company = await seed_report_books(session, report_books(form))
    for period in ("fp-2023", "fp-2024", "fp-2025"):
      sheet = await reports.generate_balance_sheet(session, company.company_id, str(company.ids[period]))
      expected = _expected(f"annual report over a ledger: {form} > builds the balance sheet of every year unchanged > {period}", company)
      assert parity_diff(sheet, expected, period, signed_zero=False) == []
