"""Port of src/lib/dates/__tests__/swedish-calendar-doors.test.ts: today, this month and this year are the Swedish
calendar's on every door. The process runs in UTC, and the clock stands at 00:30 on New Year's Day in Sweden, still
31 December in UTC: the two night hours in which a UTC or process-zone read answers last year.

The TS stubbed TZ=UTC and faked Date. Here the `new_year_night` fixture sets TZ=UTC for the process (time.tzset) and
replaces `datetime`/`date` in the modules whose doors read the clock, so `now()`/`today()` answer that instant.
The TS's Supabase mocks recorded the filter a door sent; here a recording session records the parameters.

Each door waits for its subject at the f55bc8614 pin: the subjects ported at the previous pin are behind_pin on their
owners' delta rows (tenancy, salary, bookkeeping, ledger, platform.delta.07); the unported ones are needs_stub. Every
one of the 23 TS cases has its counterpart.
"""

import sys
import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from api.common import dates
from api.common.api_schemas.salary import OpeningBalancesFieldsSchema
from api.common.zod import safe_parse
from api.tests.port_manifest import behind_pin

NEW_YEAR_NIGHT = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
AB = {"fiscal_year_start_month": 1, "entity_type": "aktiebolag"}
DEADLINE_SETTINGS = {**AB, "moms_period": "monthly", "vat_registered": True, "tax_assessment_notices": []}

_REAL_DATETIME, _REAL_DATE = datetime, date
# The modules whose doors read the clock without being handed it.
_CLOCK_READERS = (
  "api.common.dates",
  "api.companies.company_helpers",
  "api.common.invariants.org_number",
  "api.salary.personnummer",
  "api.bookkeeping.rules_service",
  "api.currency.riksbanken",
)


class _FrozenMeta(type):
  def __instancecheck__(cls, obj: object) -> bool:
    return isinstance(obj, _REAL_DATE if cls.__name__ == "FrozenDate" else _REAL_DATETIME)


class FrozenDatetime(_REAL_DATETIME, metaclass=_FrozenMeta):
  @classmethod
  def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
    return NEW_YEAR_NIGHT.astimezone(tz) if tz is not None else NEW_YEAR_NIGHT.astimezone().replace(tzinfo=None)

  @classmethod
  def utcnow(cls) -> datetime:  # type: ignore[override]
    return NEW_YEAR_NIGHT.replace(tzinfo=None)


class FrozenDate(_REAL_DATE, metaclass=_FrozenMeta):
  @classmethod
  def today(cls) -> date:  # type: ignore[override]
    return NEW_YEAR_NIGHT.astimezone().date()


@pytest.fixture(autouse=True)
def new_year_night(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
  monkeypatch.setenv("TZ", "UTC")
  time.tzset()
  for name in _CLOCK_READERS:
    __import__(name)
    module = sys.modules[name]
    if getattr(module, "datetime", None) is _REAL_DATETIME:
      monkeypatch.setattr(module, "datetime", FrozenDatetime)
    if getattr(module, "date", None) is _REAL_DATE:
      monkeypatch.setattr(module, "date", FrozenDate)
  yield
  monkeypatch.undo()
  time.tzset()


class _Result:
  def mappings(self) -> list[Any]:
    return []

  def all(self) -> list[Any]:
    return []

  def scalar(self) -> None:
    return None

  def scalars(self) -> "_Result":
    return self

  def first(self) -> None:
    return None


class RecordingSession:
  """Answers every statement with no rows and keeps the SQL and parameters each one was sent with."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, dict[str, Any]]] = []

  async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _Result:
    self.calls.append((str(statement), dict(params or {})))
    return _Result()


COMPANY_ID = "6f1c0a52-3b7e-4c1d-9a8e-2b4d5e6f7a80"


class TestTheProcessReallyIsOnUtcAndItReallyIsNewYearInSweden:
  def test_sets_the_stage(self) -> None:
    assert time.timezone == 0 and time.localtime().tm_gmtoff == 0
    assert NEW_YEAR_NIGHT.year == 2026
    assert dates.today_iso_stockholm(NEW_YEAR_NIGHT) == "2027-01-01"


class TestThisYear:
  @behind_pin("files", "src/lib/company/compute-fiscal-period.ts", "the bootstrapped year is the Swedish year")
  def test_compute_fiscal_period_the_first_period_of_the_v1_and_mcp_doors(self) -> None:
    from api.companies.company_helpers import compute_fiscal_period

    period = compute_fiscal_period(AB)
    assert (period.start_str, period.end_str) == ("2027-01-01", "2027-12-31")

  @behind_pin("files", "src/lib/company/fiscal-year.ts", "the fiscal year of a Date is read on the Swedish day")
  def test_the_fiscal_year_start(self) -> None:
    from api.companies.company_helpers import get_current_fiscal_year_start, get_previous_fiscal_year_start

    assert get_current_fiscal_year_start(AB, NEW_YEAR_NIGHT) == "2027-01-01"
    assert get_previous_fiscal_year_start(AB, NEW_YEAR_NIGHT) == "2026-01-01"

  @pytest.mark.needs_stub("api.reports.service.parse_ledger_as_of_date")
  def test_the_ledger_as_of_year_tolerance(self) -> None:
    from api.reports.service import parse_ledger_as_of_date

    assert parse_ledger_as_of_date("2028-06-30", NEW_YEAR_NIGHT) == {"ok": True, "asOfDate": "2028-06-30"}

  def test_the_cutover_year_of_opening_balances_takes_the_new_year(self) -> None:
    parsed = safe_parse(
      OpeningBalancesFieldsSchema,
      {"employee_id": "6f1c0a52-3b7e-4c1d-9a8e-2b4d5e6f7a81", "cutover_date": "2027-01-01", "ytd_gross": 0, "ytd_tax": 0},
    )
    issues = [] if parsed.success else [issue.path[0] if issue.path else None for issue in parsed.error.issues]
    assert "cutover_date" not in issues

  @pytest.mark.needs_stub("api.agent.service.vat_review_capture")
  async def test_the_vat_review_of_no_period_names_is_of_the_swedish_year(self) -> None:
    from api.agent.service import vat_review_capture

    session = RecordingSession()
    captured = await vat_review_capture({}, {"session": session, "company_id": COMPANY_ID})
    assert captured["period"]["year"] == 2027

  @behind_pin("files", "src/lib/invariants/org-number.ts", "the century of a ten-digit redovisare from the Swedish year")
  def test_a_ten_digit_redovisare_born_in_the_two_digit_year_we_are_in_is_this_century(self) -> None:
    from api.common.invariants.org_number import to_redovisare12

    assert to_redovisare12("2701011234", "enskild_firma") == "202701011234"

  @pytest.mark.needs_stub("api.onboarding.service.resolve_sandbox_salary_periods")
  def test_the_demo_company_of_the_year(self) -> None:
    from api.onboarding.service import build_sandbox_vat_deadline, resolve_sandbox_salary_periods

    assert resolve_sandbox_salary_periods(NEW_YEAR_NIGHT)["booked"]["year"] == 2027
    assert "2027" in build_sandbox_vat_deadline(NEW_YEAR_NIGHT)["period"]

  @behind_pin("files", "src/lib/salary/rates-calendar.ts", "the rate years from the Swedish year")
  def test_the_years_the_rate_tables_must_cover(self) -> None:
    from api.salary.rates_calendar import PAYROLL_RATES_DUE, required_years

    assert required_years(PAYROLL_RATES_DUE, NEW_YEAR_NIGHT)[0] == 2027

  @behind_pin("files", "src/lib/rules/service.ts", "the matches of this year from the Swedish year")
  async def test_the_rule_matches_of_this_year(self) -> None:
    from api.bookkeeping.rules_service import list_rule_matches

    session = RecordingSession()
    rule = {"counterparty_name": "Hyresvärden", "counterparty_aliases": []}
    await list_rule_matches(session, COMPANY_ID, rule, NEW_YEAR_NIGHT)  # type: ignore[arg-type]
    [(sql, params)] = [call for call in session.calls if "transactions" in call[0]]
    assert "date >=" in sql and params["ys"] == "2027-01-01"

  @pytest.mark.needs_stub("api.deadlines.service.generate_tax_deadlines_for_user")
  async def test_the_tax_deadline_window_opens_from_the_swedish_year(self) -> None:
    from api.deadlines.service import generate_tax_deadlines_for_user

    session = RecordingSession()
    await generate_tax_deadlines_for_user(session, COMPANY_ID, {**DEADLINE_SETTINGS, "fiscal_years": []})
    # The window is last year, this year and next (deadlineWindowYears), and the completed-row floor is a year before
    # its first: 2026 to 2028 from the Swedish 2027 gives 2025-01-01, the UTC 2026 would give 2024-01-01.
    floors = [params for sql, params in session.calls if "deadlines" in sql and "due_date >=" in sql]
    assert floors and "2025-01-01" in floors[0].values()


class TestThisMonth:
  @pytest.mark.needs_stub("api.vat.service.current_vat_period")
  def test_the_vat_period_running_and_the_last_one_ended(self) -> None:
    from api.vat.service import current_vat_period, most_recent_ended_vat_period

    assert current_vat_period("monthly", NEW_YEAR_NIGHT) == {"year": 2027, "period": 1}
    assert current_vat_period("yearly", NEW_YEAR_NIGHT) == {"year": 2027, "period": 1}
    assert most_recent_ended_vat_period("quarterly", NEW_YEAR_NIGHT) == {"year": 2026, "period": 4}
    assert most_recent_ended_vat_period("yearly", NEW_YEAR_NIGHT) == {"year": 2026, "period": 1}

  @behind_pin("files", "src/lib/salary/next-run-period.ts", "the next run and the start menu from the Swedish month")
  def test_the_next_salary_run_with_no_run_before_it_and_the_start_menu(self) -> None:
    from api.salary.next_run_period import next_run_period, run_period_choices  # type: ignore[attr-defined]

    assert next_run_period([], NEW_YEAR_NIGHT) == {"period_year": 2027, "period_month": 1}
    first = run_period_choices([], NEW_YEAR_NIGHT)[0]
    assert (first["period_year"], first["period_month"]) == (2027, 1)

  @pytest.mark.needs_stub("api.agent.service.is_salary_run_late")
  def test_a_salary_run_two_swedish_months_back_is_late(self) -> None:
    from api.agent.service import is_salary_run_late

    assert is_salary_run_late(2026, 11, NEW_YEAR_NIGHT) is True

  @behind_pin("files", "src/lib/byra/kpi-aggregate.ts", "the KPI presets end on the Swedish day")
  def test_the_kpi_presets_end_on_the_swedish_day(self) -> None:
    from api.teams.kpi import resolve_period_preset

    for preset in ("month", "ytd"):
      _, period = resolve_period_preset(preset, NEW_YEAR_NIGHT)
      assert (period.from_date, period.to_date) == ("2027-01-01", "2027-01-01")

  @pytest.mark.needs_stub("api.agent.service.count_reconciliation_due")
  async def test_the_reconciliation_nudge_wants_the_swedish_month_before(self) -> None:
    from api.agent.service import count_reconciliation_due

    class Session(RecordingSession):
      async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> Any:
        await super().execute(statement, params)
        sql = str(statement)
        if "account_reconciliations" in sql:
          return _Rows([{"account_key": "bank:a", "through_date": "2026-11-30", "reopened_at": None}])
        if "cash_accounts" in sql:
          return _Rows([{"id": "a", "iban": "SE1", "currency": "SEK", "updated_at": "2026-01-01"}])
        return _Rows([], count=0)

    assert await count_reconciliation_due(Session(), COMPANY_ID, NEW_YEAR_NIGHT) == 1


class _Rows(_Result):
  def __init__(self, rows: list[dict[str, Any]], count: int | None = None) -> None:
    self.rows, self.count = rows, count

  def mappings(self) -> list[Any]:
    return self.rows

  def all(self) -> list[Any]:
    return self.rows

  def scalar(self) -> Any:
    return self.count


class TestToday:
  @behind_pin("files", "src/lib/currency/riksbanken.ts", "exchangeRateDate reads today on the Swedish day")
  def test_the_riksbanken_rate_of_no_date_is_read_for_today_a_date_asked_for_stays(self) -> None:
    from api.currency.riksbanken import exchange_rate_date  # type: ignore[attr-defined]

    assert exchange_rate_date() == "2027-01-01"
    assert exchange_rate_date(datetime(2026, 3, 1, tzinfo=UTC)) == "2026-03-01"

  @pytest.mark.needs_stub("api.sie.service.build_sie_opening_balance_entry")
  def test_a_sie_opening_balance_with_no_fiscal_year_in_the_file_is_dated_today(self) -> None:
    from api.sie.service import build_sie_opening_balance_entry

    balanced = {
      "header": {"fiscalYears": []},
      "stats": {"fiscalYearStart": None},
      "openingBalances": [{"yearIndex": 0, "account": "1930", "amount": 100}, {"yearIndex": 0, "account": "2099", "amount": -100}],
      "closingBalances": [],
      "vouchers": [],
    }
    mapped = {"1930": "1930", "2099": "2099"}
    entry = build_sie_opening_balance_entry("period-1", balanced, mapped, 0, "A", "2099")
    assert entry is not None and entry["entry_date"] == "2027-01-01"

  @pytest.mark.needs_stub("api.sie.service.validate_sie_file")
  def test_a_sie_year_that_ended_yesterday_has_ended_on_new_years_night(self) -> None:
    from api.sie.service import validate_sie_file

    parsed = {
      "header": {
        "sieType": 4,
        "flagga": 0,
        "companyName": "Test AB",
        "currency": "SEK",
        "fiscalYears": [{"yearIndex": 0, "start": "2026-01-01", "end": "2026-12-31"}],
      },
      "accounts": [{"number": "1930", "name": "Bank"}, {"number": "3001", "name": "Försäljning"}],
      "openingBalances": [],
      "closingBalances": [],
      "resultBalances": [],
      "dimensions": [],
      "dimensionValues": [],
      "vouchers": [
        {
          "series": "A",
          "number": 1,
          "date": datetime(2026, 6, 1, tzinfo=UTC),
          "description": "Försäljning",
          "lines": [{"account": "1930", "amount": 100}, {"account": "3001", "amount": -100}],
        }
      ],
      "stats": {},
      "issues": [],
    }
    warnings = validate_sie_file(parsed)["warnings"]
    assert any("omföring" in warning.lower() for warning in warnings)

  @pytest.mark.needs_stub("api.tax.service.build_info_sru")
  def test_an_sru_file_is_stamped_on_the_swedish_date_and_clock(self) -> None:
    from api.tax.service import build_info_sru

    info = build_info_sru({"identity12": "165566778899", "name": "Test AB"}, NEW_YEAR_NIGHT)
    assert "#SKAPAD 20270101 003000" in info

  @behind_pin("files", "src/lib/salary/personnummer-format.ts", "the century of a ten-digit personnummer from the Swedish day")
  def test_a_ten_digit_personnummer_born_today_is_this_century(self) -> None:
    from api.salary.personnummer import expand_personnummer_to_12

    assert expand_personnummer_to_12("270101-1234", NEW_YEAR_NIGHT) == "202701011234"


def _as_of_args(session: RecordingSession, function: str) -> list[dict[str, Any]]:
  return [params for sql, params in session.calls if function in sql]


@pytest.mark.needs_stub("api.reports.ledgers.generate_ar_ledger")
class TestTheReskontraAsOfYesterdayIsHistory:
  async def test_generate_ar_ledger_reconstructs_31_december(self) -> None:
    from api.reports.ledgers import generate_ar_ledger

    session = RecordingSession()
    await generate_ar_ledger(session, COMPANY_ID, "2026-12-31")  # type: ignore[arg-type]
    [args] = _as_of_args(session, "get_ar_ledger_invoices")
    assert args.get("p_as_of_date") == "2026-12-31"

  async def test_generate_supplier_ledger_reconstructs_31_december(self) -> None:
    from api.reports.ledgers import generate_supplier_ledger

    session = RecordingSession()
    await generate_supplier_ledger(session, COMPANY_ID, "2026-12-31")  # type: ignore[arg-type]
    assert any(params.get("p_as_of_date") == "2026-12-31" for _, params in session.calls)
