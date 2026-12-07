"""Ports of src/lib/company/__tests__/compute-fiscal-period.test.ts (21), connection-iban.test.ts (10),
fiscal-year.test.ts (11), first-year-defaults.test.ts (9), offers-payroll.test.ts (3) and snapshot-bank.test.ts (13).
vi.useFakeTimers/setSystemTime is the module clock `_today` replaced. Cases whose subject the pin changed and
tenancy.delta.07 brings are behind_pin on that subject's row."""

from datetime import UTC, date, datetime

import pytest
from api.common.dates import today_iso_stockholm
from api.companies import company_helpers
from api.companies.company_helpers import (
  FirstYearDefaults,
  bankgiro_from_tic_snapshot,
  compute_fiscal_period,
  days_between,
  derive_first_year_defaults,
  format_iban_groups,
  get_current_fiscal_year_start,
  get_previous_fiscal_year_start,
  offers_payroll,
  parse_start_month_day,
  unique_connection_iban,
)
from api.companies.entity_type import ENTITY_TYPES
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture

pytestmark = pytest.mark.usefixtures("owner_fakes")

COMPUTE_AT_PIN = behind_pin("files", "src/lib/company/compute-fiscal-period.ts", "the running year and the first-year name (tenancy.delta.07)")
FISCAL_YEAR_AT_PIN = behind_pin("files", "src/lib/company/fiscal-year.ts", "fiscalYearStartMonthFor (tenancy.delta.07)")
FIRST_YEAR_AT_PIN = behind_pin("files", "src/lib/company/first-year-defaults.ts", "the registration day as first_year_start (tenancy.delta.07)")
FORMS_AT_PIN = behind_pin("files", "src/lib/company/entity-type.ts", "bostadsrattsforening joins ENTITY_TYPES (tenancy.delta.07)")


# ── compute-fiscal-period.test.ts ────────────────────────────────────


@pytest.fixture
def frozen_today(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(company_helpers, "_today", lambda: date(2026, 7, 24))


@pytest.mark.usefixtures("frozen_today")
class TestComputeFiscalPeriod:
  def test_derives_a_calendar_year_from_start_month_1(self) -> None:
    result = compute_fiscal_period({"fiscal_year_start_month": 1, "entity_type": "aktiebolag"})
    assert result.error is None
    assert (result.start_str, result.end_str, result.period_name) == ("2026-01-01", "2026-12-31", "Räkenskapsår 2026")

  def test_defaults_to_a_calendar_year_when_start_month_is_missing(self) -> None:
    result = compute_fiscal_period({"entity_type": "aktiebolag"})
    assert result.error is None
    assert (result.start_str, result.end_str) == ("2026-01-01", "2026-12-31")

  def test_derives_a_broken_fiscal_year_crossing_the_year_end(self) -> None:
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"})
    assert result.error is None
    assert (result.start_str, result.end_str, result.period_name) == ("2026-07-01", "2027-06-30", "Räkenskapsår 2026/2027")

  def test_forces_enskild_firma_onto_the_calendar_year_regardless_of_start_month(self) -> None:
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "enskild_firma"})
    assert result.error is None
    assert (result.start_str, result.end_str, result.period_name) == ("2026-01-01", "2026-12-31", "Räkenskapsår 2026")

  def test_uses_first_year_dates_verbatim_same_year_name(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-03-14", "first_year_end": "2026-12-31"}
    )
    assert result.error is None
    assert (result.start_str, result.end_str, result.period_name) == ("2026-03-14", "2026-12-31", "Första räkenskapsåret 2026")

  @COMPUTE_AT_PIN
  def test_names_a_first_year_so_the_deadline_schedule_knows_no_year_came_before_it(self) -> None:
    is_declared_first_fiscal_year_name = company_helpers.is_declared_first_fiscal_year_name  # type: ignore[attr-defined]
    first = compute_fiscal_period({"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-04-01", "first_year_end": "2026-12-31"})
    assert is_declared_first_fiscal_year_name(first.period_name) is True
    ordinary = compute_fiscal_period({"entity_type": "aktiebolag", "fiscal_year_start_month": 1})
    assert is_declared_first_fiscal_year_name(ordinary.period_name) is False

  def test_allows_a_mid_month_start_date_only_for_the_first_year(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-03-14", "first_year_end": "2027-06-30"}
    )
    assert result.error is None
    assert result.period_name == "Första räkenskapsåret 2026/2027"

  def test_accepts_an_extended_first_year_up_to_18_months(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-07-01", "first_year_end": "2027-12-31"}
    )
    assert result.error is None
    assert result.period_name == "Första räkenskapsåret 2026/2027"

  def test_rejects_a_first_year_longer_than_18_months(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-01-01", "first_year_end": "2027-12-31"}
    )
    assert "exceeds maximum 18 months" in (result.error or "")
    assert (result.start_str, result.end_str, result.period_name) == ("", "", "")

  def test_accepts_a_first_year_shorter_than_6_months(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-10-01", "first_year_end": "2026-12-31"}
    )
    assert result.error is None
    assert (result.start_str, result.end_str) == ("2026-10-01", "2026-12-31")

  def test_rejects_an_end_date_that_is_not_the_last_day_of_a_month(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-03-01", "first_year_end": "2026-12-30"}
    )
    assert "last day of a month" in (result.error or "")

  def test_rejects_an_end_before_the_start(self) -> None:
    result = compute_fiscal_period(
      {"entity_type": "aktiebolag", "is_first_fiscal_year": True, "first_year_start": "2026-06-01", "first_year_end": "2026-05-31"}
    )
    assert "must be after" in (result.error or "")

  def test_falls_back_to_the_standard_branch_when_first_year_dates_are_incomplete(self) -> None:
    result = compute_fiscal_period({"entity_type": "aktiebolag", "is_first_fiscal_year": True, "fiscal_year_start_month": 1})
    assert result.error is None
    assert (result.start_str, result.end_str) == ("2026-01-01", "2026-12-31")


def set_system_time(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
  """vi.setSystemTime: the module clock reads this instant (its Stockholm calendar day)."""
  monkeypatch.setattr(company_helpers, "_today", lambda: date.fromisoformat(today_iso_stockholm(instant)))


STOCKHOLM_NOON = {"hour": 11, "tzinfo": UTC}


class TestTheRunningYearOfABrokenFiscalYear:
  """A company past its first räkenskapsår is onboarded into the year that is running today, never one that has not
  started (crm#2129)."""

  @COMPUTE_AT_PIN
  def test_starts_last_calendar_year_when_today_is_before_the_start_month(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2027, 1, 15, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"})
    assert result.error is None
    assert (result.start_str, result.end_str, result.period_name) == ("2026-07-01", "2027-06-30", "Räkenskapsår 2026/2027")

  @COMPUTE_AT_PIN
  def test_still_holds_on_the_last_day_of_that_year(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2027, 6, 30, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str) == ("2026-07-01", "2027-06-30")

  def test_moves_to_the_new_year_on_its_first_day(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2027, 7, 1, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str, result.period_name) == ("2027-07-01", "2028-06-30", "Räkenskapsår 2027/2028")

  def test_reads_the_date_in_stockholm_not_utc_on_the_night_the_year_turns(self, monkeypatch: pytest.MonkeyPatch) -> None:
    # 22:30 UTC on 30 June is already 1 July in Stockholm.
    set_system_time(monkeypatch, datetime(2027, 6, 30, 22, 30, tzinfo=UTC))
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str) == ("2027-07-01", "2028-06-30")

  @COMPUTE_AT_PIN
  def test_gives_a_december_start_the_year_that_began_last_december(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2026, 11, 22, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 12, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str, result.period_name) == ("2025-12-01", "2026-11-30", "Räkenskapsår 2025/2026")

  @COMPUTE_AT_PIN
  def test_ends_a_year_that_starts_in_march_on_29_february_in_a_leap_year(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2028, 1, 15, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 3, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str) == ("2027-03-01", "2028-02-29")

  def test_keeps_an_enskild_firma_on_the_running_calendar_year_before_july(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2027, 1, 15, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 7, "entity_type": "enskild_firma"})
    assert result.error is None
    assert (result.start_str, result.end_str) == ("2027-01-01", "2027-12-31")

  def test_keeps_the_calendar_year_for_a_january_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
    set_system_time(monkeypatch, datetime(2027, 1, 15, **STOCKHOLM_NOON))
    result = compute_fiscal_period({"fiscal_year_start_month": 1, "entity_type": "aktiebolag"})
    assert (result.start_str, result.end_str, result.period_name) == ("2027-01-01", "2027-12-31", "Räkenskapsår 2027")


# ── connection-iban.test.ts ──────────────────────────────────────────

IBAN_A = "SE3550000000054910000003"
IBAN_B = "SE4550000000058398257466"


class TestUniqueConnectionIban:
  def test_returns_null_for_non_array_input(self) -> None:
    assert unique_connection_iban(None) is None
    assert unique_connection_iban("rows") is None
    assert unique_connection_iban({"iban": IBAN_A}) is None

  def test_returns_null_for_an_empty_result(self) -> None:
    assert unique_connection_iban([]) is None

  def test_returns_the_iban_when_exactly_one_account_carries_one(self) -> None:
    assert unique_connection_iban([{"iban": IBAN_A}]) == IBAN_A

  def test_normalises_spacing_and_case(self) -> None:
    assert unique_connection_iban([{"iban": "se35 5000 0000 0549 1000 0003"}]) == IBAN_A

  def test_treats_the_same_iban_across_several_accounts_as_one(self) -> None:
    assert unique_connection_iban([{"iban": IBAN_A}, {"iban": "SE35 5000 0000 0549 1000 0003"}]) == IBAN_A

  def test_returns_null_when_accounts_disagree_no_guessing_between_banks(self) -> None:
    assert unique_connection_iban([{"iban": IBAN_A}, {"iban": IBAN_B}]) is None

  def test_skips_rows_without_a_usable_iban(self) -> None:
    assert unique_connection_iban([None, "not-a-row", {"iban": None}, {"iban": 42}, {"iban": "NOT-AN-IBAN"}, {"iban": IBAN_A}]) == IBAN_A

  def test_returns_null_when_only_invalid_ibans_exist(self) -> None:
    assert unique_connection_iban([{"iban": "SE12"}, {"iban": ""}]) is None


class TestFormatIbanGroups:
  def test_groups_the_iban_in_blocks_of_four(self) -> None:
    assert format_iban_groups(IBAN_A) == "SE35 5000 0000 0549 1000 0003"

  def test_leaves_a_trailing_partial_group_intact(self) -> None:
    assert format_iban_groups("SE355000") == "SE35 5000"
    assert format_iban_groups("SE3550001") == "SE35 5000 1"


# ── fiscal-year.test.ts ──────────────────────────────────────────────

MAY_21 = date(2026, 5, 21)


@FISCAL_YEAR_AT_PIN
class TestFiscalYearStartMonthFor:
  def test_reads_the_setting_january_when_there_is_none(self) -> None:
    fiscal_year_start_month_for = company_helpers.fiscal_year_start_month_for  # type: ignore[attr-defined]
    assert fiscal_year_start_month_for({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"}) == 7
    assert fiscal_year_start_month_for({"entity_type": "aktiebolag"}) == 1
    assert fiscal_year_start_month_for(None) == 1

  def test_keeps_a_form_bound_to_the_calendar_year_in_january_whatever_the_setting_says(self) -> None:
    fiscal_year_start_month_for = company_helpers.fiscal_year_start_month_for  # type: ignore[attr-defined]
    assert fiscal_year_start_month_for({"fiscal_year_start_month": 7, "entity_type": "enskild_firma"}) == 1


class TestGetCurrentFiscalYearStart:
  def test_returns_jan_1_of_current_year_for_calendar_year_fiscals(self) -> None:
    assert get_current_fiscal_year_start({"fiscal_year_start_month": 1, "entity_type": "aktiebolag"}, MAY_21) == "2026-01-01"

  def test_returns_previous_year_july_1_when_today_is_before_july_with_a_july_fiscal_start(self) -> None:
    assert get_current_fiscal_year_start({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"}, MAY_21) == "2025-07-01"

  def test_returns_current_year_july_1_when_today_is_after_july_with_a_july_fiscal_start(self) -> None:
    assert get_current_fiscal_year_start({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"}, date(2026, 9, 15)) == "2026-07-01"

  def test_locks_enskild_firma_to_calendar_year_even_with_a_non_jan_setting(self) -> None:
    assert get_current_fiscal_year_start({"fiscal_year_start_month": 7, "entity_type": "enskild_firma"}, MAY_21) == "2026-01-01"

  def test_defaults_to_jan_1_when_settings_are_missing(self) -> None:
    assert get_current_fiscal_year_start(None, MAY_21) == "2026-01-01"


class TestGetPreviousFiscalYearStart:
  def test_returns_prior_calendar_year_for_calendar_fiscals(self) -> None:
    assert get_previous_fiscal_year_start({"fiscal_year_start_month": 1, "entity_type": "aktiebolag"}, MAY_21) == "2025-01-01"

  def test_handles_july_fiscal_start_correctly(self) -> None:
    assert get_previous_fiscal_year_start({"fiscal_year_start_month": 7, "entity_type": "aktiebolag"}, MAY_21) == "2024-07-01"


class TestDaysBetween:
  def test_counts_whole_days_between_two_dates(self) -> None:
    assert days_between("2026-01-01", "2026-01-11") == 10

  def test_returns_0_when_from_is_after_to(self) -> None:
    assert days_between("2026-05-21", "2026-05-01") == 0


# ── first-year-defaults.test.ts ──────────────────────────────────────

NOW = datetime(2026, 7, 24, 12, tzinfo=UTC).timestamp() * 1000
MONTH_MS = 1000 * 60 * 60 * 24 * 30.44
EMPTY = FirstYearDefaults(is_first_fiscal_year=False, first_year_start=None)


class TestParseStartMonthDay:
  def test_parses_a_tic_mm_dd_into_the_start_month(self) -> None:
    assert parse_start_month_day("07-01") == 7
    assert parse_start_month_day("1-15") == 1
    assert parse_start_month_day("12-31") == 12

  def test_returns_null_for_missing_input(self) -> None:
    assert parse_start_month_day(None) is None
    assert parse_start_month_day("") is None

  def test_returns_null_for_malformed_or_out_of_range_input(self) -> None:
    for value in ("July 1", "2026-07-01", "13-01", "0-15"):
      assert parse_start_month_day(value) is None


class TestDeriveFirstYearDefaults:
  def test_pre_checks_first_year_for_a_company_registered_11_months_ago(self) -> None:
    result = derive_first_year_defaults(NOW - 11 * MONTH_MS, NOW)
    assert result.is_first_fiscal_year is True
    assert result.first_year_start is not None

  def test_does_not_pre_check_for_a_company_registered_13_months_ago(self) -> None:
    assert derive_first_year_defaults(NOW - 13 * MONTH_MS, NOW) == EMPTY

  def test_does_not_pre_check_at_exactly_12_months(self) -> None:
    assert derive_first_year_defaults(NOW - 12 * MONTH_MS, NOW).is_first_fiscal_year is False

  def test_extends_the_window_to_18_months_when_the_registry_shows_no_closed_period(self) -> None:
    assert derive_first_year_defaults(NOW - 13 * MONTH_MS, NOW, no_closed_period=True).is_first_fiscal_year is True
    assert derive_first_year_defaults(NOW - 19 * MONTH_MS, NOW, no_closed_period=True).is_first_fiscal_year is False

  @FIRST_YEAR_AT_PIN
  def test_seeds_first_year_start_as_the_utc_registration_day_not_the_1st_of_its_month(self) -> None:
    registered = datetime(2026, 3, 14, 10, tzinfo=UTC).timestamp() * 1000
    result = derive_first_year_defaults(registered, NOW)
    assert result.is_first_fiscal_year is True
    assert result.first_year_start == "2026-03-14"

  def test_returns_falsy_defaults_for_missing_or_invalid_registration_dates(self) -> None:
    assert derive_first_year_defaults(None, NOW) == EMPTY
    assert derive_first_year_defaults(0, NOW) == EMPTY
    assert derive_first_year_defaults(float("nan"), NOW) == EMPTY


# ── offers-payroll.test.ts ───────────────────────────────────────────


class TestOffersPayroll:
  @pytest.mark.parametrize(
    ("entity_type", "pays_salaries", "expected"),
    [
      ("aktiebolag", False, True),
      ("aktiebolag", True, True),
      ("ideell_forening", False, True),
      ("ideell_forening", True, True),
      ("ekonomisk_forening", False, True),
      ("ekonomisk_forening", True, True),
      pytest.param("bostadsrattsforening", False, True, marks=FORMS_AT_PIN),
      ("bostadsrattsforening", True, True),
      ("enskild_firma", False, False),
      ("enskild_firma", True, True),
    ],
  )
  def test_form_with_pays_salaries(self, entity_type: str, pays_salaries: bool, expected: bool) -> None:
    assert offers_payroll(entity_type, pays_salaries) is expected

  @FORMS_AT_PIN
  def test_covers_every_legal_form_in_the_registry(self) -> None:
    assert sorted(ENTITY_TYPES) == ["aktiebolag", "bostadsrattsforening", "ekonomisk_forening", "enskild_firma", "ideell_forening"]

  @pytest.mark.parametrize("entity_type", [None, "handelsbolag", "AB"])
  def test_leaves_an_unresolved_form_to_the_flag_alone(self, entity_type: str | None) -> None:
    assert offers_payroll(entity_type, False) is False
    assert offers_payroll(entity_type, None) is False
    assert offers_payroll(entity_type, True) is True


# ── snapshot-bank.test.ts (subject ported early from tenancy.api.04) ─

# 5402-9681 is a Luhn-valid synthetic bankgiro; 5402-9682 fails the check.
VALID_BG = "54029681"
INVALID_BG = "54029682"
ORG = "5566778899"
_ABSENT = object()


def snapshot(**overrides: object) -> dict[str, object]:
  base: dict[str, object] = {"orgNumber": ORG, "bankAccounts": [{"type": "bankgiro", "accountNumber": VALID_BG}]}
  for key, value in overrides.items():
    if value is _ABSENT:
      base.pop(key, None)
    else:
      base[key] = value
  return base


class TestBankgiroFromTicSnapshot:
  def test_returns_null_for_null_undefined_and_non_object_snapshots(self) -> None:
    assert bankgiro_from_tic_snapshot(None, ORG) is None
    assert bankgiro_from_tic_snapshot("a string", ORG) is None

  def test_returns_null_when_bank_accounts_is_missing_or_not_an_array(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=_ABSENT), ORG) is None
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts="nope"), ORG) is None
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=None), ORG) is None

  def test_returns_null_when_only_non_bankgiro_accounts_exist(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=[{"type": "plusgiro", "accountNumber": "1234567"}]), ORG) is None

  def test_returns_the_digits_of_a_valid_bankgiro_account(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(), ORG) == VALID_BG

  def test_strips_hyphens_and_spaces_from_the_registry_value(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=[{"type": "bankgiro", "accountNumber": "5402-9681"}]), ORG) == VALID_BG

  def test_skips_bankgiro_entries_that_fail_the_luhn_check(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=[{"type": "bankgiro", "accountNumber": INVALID_BG}]), ORG) is None

  def test_skips_malformed_entries_and_finds_a_later_valid_one(self) -> None:
    accounts = [None, {"type": "bankgiro"}, {"type": "bankgiro", "accountNumber": 12345}, {"type": "bankgiro", "accountNumber": VALID_BG}]
    assert bankgiro_from_tic_snapshot(snapshot(bankAccounts=accounts), ORG) == VALID_BG

  def test_returns_null_when_the_snapshot_describes_a_different_org(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber="5511223344"), ORG) is None

  def test_returns_null_when_the_snapshot_has_no_org_number_to_prove_identity(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber=_ABSENT), ORG) is None
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber=5566778899), ORG) is None

  def test_returns_null_when_the_company_org_number_is_missing_or_empty(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(), None) is None
    assert bankgiro_from_tic_snapshot(snapshot(), "") is None

  def test_matches_org_numbers_regardless_of_hyphenation(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber="556677-8899"), ORG) == VALID_BG
    assert bankgiro_from_tic_snapshot(snapshot(), "556677-8899") == VALID_BG

  def test_matches_a_12_digit_personnummer_against_its_10_digit_form(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber="198012311234"), "801231-1234") == VALID_BG
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber="8012311234"), "19801231-1234") == VALID_BG

  def test_does_not_match_on_partial_digit_overlap(self) -> None:
    assert bankgiro_from_tic_snapshot(snapshot(orgNumber="66778899"), ORG) is None
