"""The report behind the wizard's preflight step (src/lib/bokslut/__tests__/readiness-aggregator.test.ts). The company, its periods and
its settings are in Postgres; the checks the report composes, each covered beside its own code, are stood in for."""

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.bookkeeping import period_service, year_end_service
from api.closing import readiness
from api.closing.asset_register_tie_out import AssetRegisterDifference
from api.closing.readiness import BokslutReadinessReport, BokslutReminder, build_bokslut_readiness_report
from api.common.format import format_currency
from api.reports import service as reports
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import (
  Seeded,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_fiscal_period,
  insert_posted_journal_entry,
  insert_user,
  seed_company,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

RECONCILED = {"difference": Decimal(0), "is_reconciled": True, "unmatched_transaction_count": 0, "unmatched_gl_line_count": 0}
TIED_OUT = {"difference": Decimal(0), "is_reconciled": True, "unconverted_fx_count": 0}

REAL_READS = {
  name: getattr(readiness, name)
  for name in ("get_reconciliation_status", "bank_rows_booked_twice", "list_reconciliation_accounts", "asset_register_differences")
}


def validation(*blockers: dict[str, str], **counts: Any) -> dict[str, Any]:
  return {
    "ready": not blockers,
    "blockers": list(blockers),
    "errors": [blocker["message"] for blocker in blockers],
    "warnings": [],
    "draftCount": 0,
    "voucherGaps": [],
    "unexplainedGaps": [],
    "sequenceMismatches": [],
    "trialBalanceBalanced": True,
    **counts,
  }


@dataclass
class Checks:
  """The checks the report composes, all clean until a test plants an answer or a failure."""

  monkeypatch: pytest.MonkeyPatch
  calls: dict[str, Calls] = field(default_factory=dict)

  def __post_init__(self) -> None:
    self.plant("validate_year_end_readiness", validation(), module=year_end_service)
    self.plant("get_reconciliation_status", RECONCILED)
    self.plant("bank_rows_booked_twice", [])
    self.plant("generate_ar_reconciliation", TIED_OUT, module=reports)
    self.plant("generate_supplier_reconciliation", TIED_OUT, module=reports)
    self.plant("list_reconciliation_accounts", [])
    self.plant("asset_register_differences", [])
    self.plant("compute_ef_declaration_preview", {"bookedSurplus": 0})

  def plant(self, name: str, answer: Any, *, module: Any = readiness) -> None:
    failure = answer if isinstance(answer, Exception) else None
    self.calls[name] = replace(self.monkeypatch, module, name, returns=answer, raises=failure)

  def count(self, name: str) -> int:
    return len(self.calls[name].args)


@pytest.fixture
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
  return Checks(monkeypatch)


async def company(session: AsyncSession, entity_type: str = "aktiebolag", accounting_method: str = "accrual") -> Seeded:
  """An open 2026 with company_settings."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type=entity_type)
  await insert_company_member(session, company_id, user_id)
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, entity_type, accounting_method) VALUES (:c, :u, :form, :method)"),
    {"c": company_id, "u": user_id, "form": entity_type, "method": accounting_method},
  )
  return Seeded(user_id, company_id, await insert_fiscal_period(session, user_id, company_id))


async def build(session: AsyncSession, seed: Seeded) -> BokslutReadinessReport:
  report = await build_bokslut_readiness_report(session, seed.company_id, seed.user_id, str(seed.fiscal_period_id))
  json.dumps(report)  # the endpoint answers it as is
  return report


def reminder(report: BokslutReadinessReport, code: str) -> BokslutReminder | None:
  return next((each for each in report["reminders"] if each["code"] == code), None)


class TestTheReport:
  async def test_a_clean_year_is_ready_and_has_no_reminders(self, session: AsyncSession, checks: Checks) -> None:
    seed = await company(session)
    cash_account_id = await insert_cash_account(session, seed.company_id, "1930", is_primary=True)
    report = await build(session, seed)
    assert (report["ready"], report["blockers"], report["blockerItems"], report["reminders"]) == (True, [], [], [])
    assert report["entityType"] == "aktiebolag"
    assert report["reconciliation"] == RECONCILED
    assert report["period"] == {
      "id": str(seed.fiscal_period_id),
      "name": "2026",
      "period_start": "2026-01-01",
      "period_end": "2026-12-31",
      "is_closed": False,
      "locked_at": None,
      "closing_entry_id": None,
    }
    # One cash account's bank side against its own ledger side, never every SEK account against 1930.
    [args] = checks.calls["get_reconciliation_status"].args
    assert args[1:] == (seed.company_id, "2026-01-01", "2026-12-31", "1930", "SEK", str(cash_account_id), True)

  async def test_passes_the_blockers_through_with_their_codes(self, session: AsyncSession, checks: Checks) -> None:
    drafts = {"code": "DRAFT_ENTRIES", "message": "3 utkast måste bokföras eller raderas innan bokslut"}
    checks.plant("validate_year_end_readiness", validation(drafts, draftCount=3), module=year_end_service)
    report = await build(session, await company(session))
    assert (report["ready"], report["blockers"], report["blockerItems"], report["draftCount"]) == (False, [drafts["message"]], [drafts], 3)

  async def test_passes_the_kontantmetod_cut_off_blocker_through(self, session: AsyncSession, checks: Checks) -> None:
    message = "2 obetalda fakturor var utestående vid periodens slut. Förhandsgranska och bokför kontantmetodens bokslutsavgränsning."
    blocker = {"code": "KONTANTMETOD_CUTOFF_REQUIRED", "message": message}
    checks.plant("validate_year_end_readiness", validation(blocker), module=year_end_service)
    report = await build(session, await company(session, "enskild_firma", "cash"))
    assert report["ready"] is False
    assert blocker in report["blockerItems"]

  async def test_reads_the_form_of_the_company_without_settings(self, session: AsyncSession, checks: Checks) -> None:
    assert (await build(session, await seed_company(session)))["entityType"] == "aktiebolag"
    # And the tie-outs of faktureringsmetoden, the default.
    assert checks.count("generate_ar_reconciliation") == 1

  async def test_warns_of_a_missing_year_in_the_chain(self, session: AsyncSession, checks: Checks) -> None:
    seed = await company(session)
    await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024")
    [warning] = (await build(session, seed))["warnings"]
    assert warning.startswith("Räkenskapsår saknas: 2025-01-01 till 2025-12-31 (mellan 2024 och 2026).")


async def test_the_reads_it_composes_answer_for_a_company_with_nothing_in_its_books(
  session: AsyncSession, checks: Checks, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Nothing stood in for but what reports has not ported yet and the validation."""
  for name, read in REAL_READS.items():
    monkeypatch.setattr(readiness, name, read)
  seed = await company(session)
  await insert_cash_account(session, seed.company_id, "1930", is_primary=True)
  report = await build(session, seed)
  assert report["reconciliation"] == RECONCILED
  assert [(each["code"], each["message"].split(".")[0]) for each in report["reminders"]] == [
    ("bilagor_unsigned", "1 av 1 balanskonton är inte signerade per balansdagen 2026-12-31")
  ]


class TestThePeriod:
  async def test_one_the_company_does_not_have_is_refused(self, session: AsyncSession, checks: Checks) -> None:
    seed, other = await company(session), await company(session)
    for missing in (str(other.fiscal_period_id), str(uuid4()), "undefined"):
      with pytest.raises(Exception, match="Fiscal period not found") as refused:
        await build_bokslut_readiness_report(session, seed.company_id, seed.user_id, missing)
      assert getattr(refused.value, "code", None) == "PERIOD_NOT_FOUND"

  async def test_a_read_that_failed_is_a_failure_not_a_missing_period(self, session: AsyncSession, checks: Checks, monkeypatch: pytest.MonkeyPatch) -> None:
    timeout = DBAPIError("SELECT", {}, Exception("canceling statement due to statement timeout"))
    replace(monkeypatch, period_service, "fetch_period", raises=timeout)
    with pytest.raises(RuntimeError, match=r"read failed.*statement timeout") as failed:
      await build(session, await company(session))
    assert getattr(failed.value, "code", None) is None


class TestTheBankSnapshot:
  @pytest.mark.parametrize(
    ("unmatched", "message"),
    [(7, "7 banktransaktioner är inte matchade. Avstäm banken innan bokslut."), (0, "Bankavstämningen visar en differens på 1234.50 kr.")],
  )
  async def test_an_unreconciled_bank_is_a_warning_and_no_blocker(self, session: AsyncSession, checks: Checks, unmatched: int, message: str) -> None:
    status = {**RECONCILED, "is_reconciled": False, "unmatched_transaction_count": unmatched, "difference": Decimal("1234.5")}
    checks.plant("get_reconciliation_status", status)
    report = await build(session, await company(session))
    expected = {"code": "bank_reconciliation_incomplete", "severity": "warning", "message": message, "href": "/reconciliation"}
    assert report["reminders"] == [expected]
    assert report["ready"] is True

  async def test_is_dropped_when_the_cash_account_lookup_fails(self, session: AsyncSession, checks: Checks) -> None:
    """Never replaced by an unscoped read, which pools every account."""
    checks.plant("resolve_cash_account_scope", RuntimeError("Kunde inte hämta kassakonto 1930"))
    assert (await build(session, await company(session)))["reconciliation"] is None
    assert checks.count("get_reconciliation_status") == 0

  async def test_a_failed_read_costs_only_the_snapshot(self, session: AsyncSession, checks: Checks) -> None:
    checks.plant("get_reconciliation_status", RuntimeError("boom"))
    report = await build(session, await company(session))
    assert (report["reconciliation"], report["reminders"], report["ready"]) == (None, [], True)


class TestTheEfPreview:
  @pytest.mark.parametrize(("surplus", "reminded"), [(80_000, True), (50_000, False)])
  async def test_a_surplus_above_the_sparrbelopp_asks_an_enskild_firma_for_its_kapitalunderlag(
    self, session: AsyncSession, checks: Checks, surplus: int, reminded: bool
  ) -> None:
    checks.plant("compute_ef_declaration_preview", {"bookedSurplus": surplus})
    seed = await company(session, "enskild_firma")
    report = await build(session, seed)
    assert report["entityType"] == "enskild_firma"
    assert (reminder(report, "ef_kapitalunderlag_missing") is not None) is reminded
    [args] = checks.calls["compute_ef_declaration_preview"].args
    assert args[1:] == (seed.company_id, str(seed.fiscal_period_id), {"entityType": "enskild_firma"})

  @pytest.mark.parametrize("entity_type", ["aktiebolag", "ideell_forening"])
  async def test_no_other_form_gets_one(self, session: AsyncSession, checks: Checks, entity_type: str) -> None:
    assert (await build(session, await company(session, entity_type)))["entityType"] == entity_type
    assert checks.count("compute_ef_declaration_preview") == 0


class TestTheReskontraTieOuts:
  async def test_mismatches_are_warnings(self, session: AsyncSession, checks: Checks) -> None:
    checks.plant("generate_ar_reconciliation", {**TIED_OUT, "is_reconciled": False, "difference": Decimal(5000)}, module=reports)
    # Rows that cannot be converted make the difference unreliable: said instead of a phantom amount.
    checks.plant("generate_supplier_reconciliation", {**TIED_OUT, "is_reconciled": False, "unconverted_fx_count": 2}, module=reports)
    seed = await company(session)
    report = await build(session, seed)
    assert report["reminders"] == [
      {
        "code": "ar_reconciliation_mismatch",
        "severity": "warning",
        "message": "Kundreskontran stämmer inte mot konto 1510: differens 5000.00 kr. Kontrollera obetalda kundfakturor innan bokslut.",
        "href": "/reports/kundreskontra",
      },
      {
        "code": "ap_reconciliation_mismatch",
        "severity": "warning",
        "message": "Leverantörsreskontran kan inte stämmas av mot konto 2440: 2 fakturor i utländsk valuta saknar valutakurs.",
        "href": "/reports/supplier-ledger",
      },
    ]
    assert report["ready"] is True
    [args] = checks.calls["generate_ar_reconciliation"].args
    assert args[1:] == (seed.company_id, str(seed.fiscal_period_id))

  async def test_are_not_run_under_kontantmetoden(self, session: AsyncSession, checks: Checks) -> None:
    """Open invoices are not on 1510/2440 there until the cut-off."""
    await build(session, await company(session, "enskild_firma", "cash"))
    assert (checks.count("generate_ar_reconciliation"), checks.count("generate_supplier_reconciliation")) == (0, 0)

  async def test_one_that_fails_leaves_the_other(self, session: AsyncSession, checks: Checks) -> None:
    checks.plant("generate_ar_reconciliation", RuntimeError("boom"), module=reports)
    report = await build(session, await company(session))
    assert (report["ready"], report["reminders"]) == (True, [])
    assert checks.count("generate_supplier_reconciliation") == 1


class TestTheSignOffs:
  async def test_counts_the_balance_accounts_not_signed_per_balansdagen(self, session: AsyncSession, checks: Checks) -> None:
    signed = [("bank:1", None, "2026-12-31"), ("bank:2", "bank:1", None), ("manual:1510", None, "2026-11-30"), ("manual:2350", None, None)]
    accounts = [{"account_key": key, "superseded_by": superseded, "signed_off_through": through} for key, superseded, through in signed]
    checks.plant("list_reconciliation_accounts", accounts)
    assert (await build(session, await company(session)))["reminders"] == [
      {
        "code": "bilagor_unsigned",
        "severity": "warning",
        "message": "2 av 3 balanskonton är inte signerade per balansdagen 2026-12-31. "
        + "Bokslutsbilagorna samlar avstämning, underlag och signering per konto.",
        "href": "/reports/bokslutsbilagor",
      }
    ]
    window = {"today": "2026-12-31", "window_from": "2026-01-01", "window_to": "2026-12-31", "with_status": False}
    assert checks.calls["list_reconciliation_accounts"].kwargs == [window]

  async def test_says_so_when_every_account_is_signed_and_nothing_when_the_read_fails(self, session: AsyncSession, checks: Checks) -> None:
    seed = await company(session)
    checks.plant("list_reconciliation_accounts", [{"superseded_by": None, "signed_off_through": "2026-12-31"}])
    done = reminder(await build(session, seed), "bilagor_unsigned")
    assert done
    assert (done["severity"], done["message"]) == (
      "info",
      "Alla 1 balanskonton är signerade per balansdagen 2026-12-31. Bokslutsbilagorna kan skrivas ut.",
    )
    checks.plant("list_reconciliation_accounts", RuntimeError("down"))
    assert (await build(session, seed))["reminders"] == []


async def insert_sie_import(session: AsyncSession, seed: Seeded, status: str = "completed", job_state: str | None = None, job_kind: str | None = None) -> None:
  await session.execute(
    text("""
      INSERT INTO sie_imports (company_id, user_id, fiscal_period_id, filename, file_hash, sie_type, status, job_state, job_kind)
      VALUES (:c, :u, :p, 'x.se', :hash, 4, :status, :state, COALESCE(:kind, 'import'))
    """),
    {"c": seed.company_id, "u": seed.user_id, "p": seed.fiscal_period_id, "hash": uuid4().hex, "status": status, "state": job_state, "kind": job_kind},
  )


class TestImportedHistory:
  async def test_a_year_kept_here_holds_none(self, session: AsyncSession, checks: Checks) -> None:
    """Whatever another company, or another year of this one, has imported."""
    seed, other = await company(session), await company(session)
    await insert_posted_journal_entry(session, seed, voucher_number=1)
    await insert_posted_journal_entry(session, other, voucher_number=1, source_type="import")
    await insert_sie_import(session, other)
    next_year = await insert_fiscal_period(session, seed.user_id, seed.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
    later = Seeded(seed.user_id, seed.company_id, next_year)
    await insert_posted_journal_entry(session, later, voucher_number=1, source_type="import", entry_date=date(2027, 6, 1))
    await insert_sie_import(session, later)
    assert (await build(session, seed))["holdsImportedHistory"] is False

  async def test_an_imported_verifikat_is_history(self, session: AsyncSession, checks: Checks) -> None:
    seed = await company(session)
    await insert_posted_journal_entry(session, seed, voucher_number=1, source_type="import")
    assert (await build(session, seed))["holdsImportedHistory"] is True

  async def test_a_balances_only_sie_import_is_history_while_it_is_in_place(self, session: AsyncSession, checks: Checks) -> None:
    seed = await company(session)
    await insert_sie_import(session, seed, "failed")
    assert (await build(session, seed))["holdsImportedHistory"] is False
    await insert_sie_import(session, seed)
    assert (await build(session, seed))["holdsImportedHistory"] is True

  async def test_a_failed_read_answers_no_without_failing_the_report(self, session: AsyncSession, checks: Checks, monkeypatch: pytest.MonkeyPatch) -> None:
    replace(monkeypatch, readiness.repository, "holds_imported_history", raises=RuntimeError("timeout"))
    report = await build(session, await company(session))
    assert (report["holdsImportedHistory"], report["ready"]) == (False, True)


class TestTheAssetRegister:
  async def test_names_the_accounts_where_the_register_and_the_books_differ(self, session: AsyncSession, checks: Checks) -> None:
    accounts = ("1210", "1220", "1230", "1240")
    checks.plant("asset_register_differences", [AssetRegisterDifference(account, Decimal(120_000), Decimal("80000.50")) for account in accounts])
    seed = await company(session)
    [found] = (await build(session, seed))["reminders"]
    assert (found["code"], found["severity"], found["href"]) == ("asset_register_mismatch", "warning", "/assets")
    named = "; ".join(
      f"konto {account} har {format_currency(Decimal(120_000))} i registret och {format_currency(Decimal('80000.50'))} i bokföringen"
      for account in accounts[:3]
    )
    assert found["message"] == (
      f"Anläggningsregistret stämmer inte med bokföringen: {named} (och 1 konton till). "
      + "Avskrivningarna föreslås från registret: rätta registret eller bokföringen innan de bokförs."
    )
    assert checks.calls["asset_register_differences"].kwargs == [{"fiscal_period_id": str(seed.fiscal_period_id), "period_end": "2026-12-31"}]

  async def test_is_silent_when_the_read_fails(self, session: AsyncSession, checks: Checks) -> None:
    checks.plant("asset_register_differences", RuntimeError("down"))
    report = await build(session, await company(session))
    assert (report["reminders"], report["ready"]) == ([], True)


def booked_twice(*extras: tuple[str, int]) -> dict[str, Any]:
  return {"extra_entries": [{"journal_entry_id": f"je-{series}{number}", "voucher_series": series, "voucher_number": number} for series, number in extras]}


class TestBankRowsBookedTwice:
  @pytest.mark.parametrize(
    ("rows", "href", "message"),
    [
      (
        [booked_twice(("A", 41), ("A", 44)), booked_twice(("A", 13)), booked_twice(("B", 7))],
        "/bookkeeping/je-A13",
        "3 banktransaktioner är bokförda mer än en gång med samma rader: verifikat A13, A41, A44 (och 1 till) är extra kopior. "
        + "Återför varje extra kopia med en storno, så att bankkontot stämmer med banken.",
      ),
      (
        [booked_twice(("A", 12))],
        "/bookkeeping/je-A12",
        "1 banktransaktion är bokförd mer än en gång med samma rader: verifikat A12 är en extra kopia. "
        + "Återför den med en storno, så att bankkontot stämmer med banken.",
      ),
    ],
  )
  async def test_names_the_extra_copies_by_voucher(self, session: AsyncSession, checks: Checks, rows: list[dict[str, Any]], href: str, message: str) -> None:
    checks.plant("bank_rows_booked_twice", rows)
    report = await build(session, await company(session))
    assert report["reminders"] == [{"code": "bank_row_booked_twice", "severity": "warning", "message": message, "href": href}]
    assert (report["ready"], report["blockers"]) == (True, [])

  async def test_is_silent_when_the_read_fails(self, session: AsyncSession, checks: Checks) -> None:
    checks.plant("bank_rows_booked_twice", RuntimeError("down"))
    report = await build(session, await company(session))
    assert (report["reminders"], report["ready"], report["reconciliation"]) == ([], True, RECONCILED)
