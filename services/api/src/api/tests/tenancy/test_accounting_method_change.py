"""When accounting_method may change (src/lib/company/__tests__/accounting-method-change.test.ts, ported against real
Postgres): never while an open invoice lacks its own verifikat (on every switch), else free while the current fiscal
year has no posted verifikat, afterwards only as a stated correction."""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import accounting_method_change
from api.companies.accounting_method_change import (
  ACCOUNTING_METHOD_MID_YEAR_GUARD,
  AccountingMethodCorrection,
  check_accounting_method_change,
  record_accounting_method_correction,
)
from api.models.user import User
from api.tests.fixtures.pg import Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.tenancy.conftest import make_company
from api.tests.tenancy.owner_fakes import owner_fakes  # noqa: F401 - fixture
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("owner_fakes")]

REASON = "Fel metod valdes vid inflyttningen"


@pytest.fixture(autouse=True)
def during_2026(monkeypatch: pytest.MonkeyPatch) -> None:
  """`a_year` is the current fiscal year."""
  monkeypatch.setattr(accounting_method_change, "today_iso_stockholm", lambda: "2026-12-15")


class Log:
  def __init__(self) -> None:
    self.errors: list[str] = []

  def error(self, message: str, **_: Any) -> None:
    self.errors.append(message)


async def a_year(session: AsyncSession, user: User, company_id: UUID, posted: int = 0, *, source_type: str = "manual") -> UUID:
  period_id = await insert_fiscal_period(session, user.id, company_id, name="Räkenskapsår 2026")
  seeded = Seeded(user_id=user.id, company_id=company_id, fiscal_period_id=period_id)
  for number in range(1, posted + 1):
    await insert_posted_journal_entry(session, seeded, voucher_number=number, voucher_series="B" if source_type != "manual" else "A", source_type=source_type)
  return period_id


async def open_invoice(session: AsyncSession, user: User, company_id: UUID, *, status: str = "sent", total: int = 100) -> None:
  params = {"cp": uuid4(), "c": company_id, "u": user.id, "s": status, "t": total}
  await session.execute(text("INSERT INTO customers(id, company_id, user_id, name, customer_type) VALUES (:cp, :c, :u, 'K', 'swedish_business')"), params)
  await session.execute(
    text("""INSERT INTO invoices(company_id, user_id, customer_id, invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
              total, paid_amount, remaining_amount, vat_treatment, vat_rate)
            VALUES (:c, :u, :cp, :n, '2026-11-02', '2026-12-02', :s, 'SEK', :t, 0, :t, 0, :t, 'standard_25', 25)"""),
    {**params, "n": f"F-{uuid4().hex[:6]}"},
  )


async def open_supplier_invoice(session: AsyncSession, user: User, company_id: UUID, number: int = 1) -> None:
  params = {"cp": uuid4(), "c": company_id, "u": user.id, "n": number}
  await session.execute(text("INSERT INTO suppliers(id, company_id, user_id, name, supplier_type) VALUES (:cp, :c, :u, 'L', 'swedish_business')"), params)
  await session.execute(
    text("""INSERT INTO supplier_invoices(company_id, user_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
              received_date, status, currency, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment)
            VALUES (:c, :u, :cp, :n, 'L-1', '2026-11-02', '2026-12-02', '2026-11-02', 'registered', 'SEK', 100, 0, 100, 0, 100, 'standard_25')"""),
    params,
  )


class TestCheckAccountingMethodChange:
  async def test_is_free_when_the_method_does_not_change_without_reading_anything(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    statements: list[str] = []

    def record(*args: Any) -> None:
      statements.append(args[2])

    sync_engine = session.bind.sync_engine  # type: ignore[union-attr]
    event.listen(sync_engine, "before_cursor_execute", record)
    try:
      for stored, requested in [("accrual", "accrual"), (None, "accrual"), ("cash", None)]:
        check = await check_accounting_method_change(session, company_id, stored=stored, requested=requested, reason=None)
        assert check.kind == "free"
    finally:
      event.remove(sync_engine, "before_cursor_execute", record)
    assert statements == []

  async def test_is_free_while_the_current_fiscal_year_has_no_posted_verifikat(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await a_year(session, user, company_id)
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=None)
    assert check.kind == "free"

  async def test_is_free_when_no_fiscal_year_covers_today(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=None)
    assert check.kind == "free"

  @pytest.mark.parametrize(("stored", "requested"), [("accrual", "cash"), ("cash", "accrual")])
  async def test_refuses_a_switch_with_nothing_posted_while_an_open_invoice_has_no_verifikat(
    self, session: AsyncSession, user: User, stored: str, requested: str
  ) -> None:
    company_id = await make_company(session, user)
    period_id = await a_year(session, user, company_id)
    await open_invoice(session, user, company_id)
    check = await check_accounting_method_change(session, company_id, stored=stored, requested=requested, reason=None)
    assert check.kind == "refused"
    assert check.outcome is not None
    assert check.outcome.code == "ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES"
    assert check.outcome.details is not None
    assert {k: check.outcome.details[k] for k in ("fiscal_period_id", "open_invoices_without_verifikat", "open_supplier_invoices_without_verifikat")} == {
      "fiscal_period_id": str(period_id),
      "open_invoices_without_verifikat": 1,
      "open_supplier_invoices_without_verifikat": 0,
    }
    assert "kan inte bytas nu" in (check.outcome.message_sv or "")

  async def test_refuses_a_switch_with_no_fiscal_year_while_an_open_supplier_invoice_has_no_verifikat(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await open_supplier_invoice(session, user, company_id, 1)
    await open_supplier_invoice(session, user, company_id, 2)
    check = await check_accounting_method_change(session, company_id, stored="cash", requested="accrual", reason=None)
    assert check.outcome is not None
    assert (check.kind, check.outcome.code) == ("refused", "ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES")
    assert check.outcome.details is not None
    assert (
      check.outcome.details["fiscal_period_id"],
      check.outcome.details["fiscal_year"],
      check.outcome.details["open_supplier_invoices_without_verifikat"],
    ) == (
      None,
      None,
      2,
    )

  async def test_a_draft_a_credit_note_or_a_paid_invoice_is_not_open(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await open_invoice(session, user, company_id, status="draft")
    await open_invoice(session, user, company_id, status="paid")
    await open_invoice(session, user, company_id, total=-100)
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=None)
    assert check.kind == "free"

  async def test_refuses_a_mid_year_change_without_a_reason_and_says_how_to_correct(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    period_id = await a_year(session, user, company_id, posted=2)
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason="   ")
    assert check.outcome is not None
    assert (check.kind, check.outcome.code) == ("refused", "ACCOUNTING_METHOD_CHANGE_MID_YEAR")
    assert check.outcome.details == {
      "fiscal_period_id": str(period_id),
      "fiscal_year": "Räkenskapsår 2026",
      "posted_entries": 2,
      "correctable_with": "accounting_method_correction_reason",
    }

  async def test_refuses_a_correction_while_an_open_invoice_has_no_verifikat_reason_or_not(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await a_year(session, user, company_id, posted=1)
    await open_invoice(session, user, company_id)
    await open_supplier_invoice(session, user, company_id)
    check = await check_accounting_method_change(session, company_id, stored="cash", requested="accrual", reason=REASON)
    assert check.outcome is not None and check.outcome.details is not None
    assert check.outcome.code == "ACCOUNTING_METHOD_CHANGE_OPEN_INVOICES"
    assert (check.outcome.details["open_invoices_without_verifikat"], check.outcome.details["open_supplier_invoices_without_verifikat"]) == (1, 1)

  async def test_allows_a_stated_correction_and_names_the_invoice_flow_verifikat_for_review(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    period_id = await a_year(session, user, company_id, posted=1, source_type="invoice_created")
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=f"  {REASON}  ")
    assert check.kind == "correction"
    assert check.correction == AccountingMethodCorrection(
      from_method="accrual",
      to="cash",
      reason=REASON,
      fiscal_period_id=str(period_id),
      fiscal_year="Räkenskapsår 2026",
      posted_entries=1,
      method_timed_entries=1,
    )
    assert [w["code"] for w in check.warnings] == ["ACCOUNTING_METHOD_CORRECTED_REVIEW_ENTRIES"]
    assert "(B1)" in check.warnings[0]["message_sv"]

  async def test_allows_a_correction_with_no_warning_when_the_invoice_flows_booked_nothing(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await a_year(session, user, company_id, posted=2)
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=REASON)
    assert (check.kind, check.warnings) == ("correction", [])

  async def test_fails_closed_when_a_read_fails(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    await a_year(session, user, company_id, posted=1)
    await session.execute(text("CREATE TEMP TABLE invoices (company_id uuid) ON COMMIT DROP"))
    check = await check_accounting_method_change(session, company_id, stored="accrual", requested="cash", reason=REASON)
    assert check.outcome is not None
    assert (check.kind, check.outcome.code) == ("refused", "UNKNOWN_ERROR")
    assert check.outcome.error is not None


class TestRecordAccountingMethodCorrection:
  CORRECTION = AccountingMethodCorrection(
    from_method="accrual",
    to="cash",
    reason=REASON,
    fiscal_period_id="fp-2026",
    fiscal_year="Räkenskapsår 2026",
    posted_entries=112,
    method_timed_entries=1,
  )

  async def test_writes_who_when_and_why_to_audit_log_as_a_passed_guard(self, session: AsyncSession, user: User) -> None:
    company_id = await make_company(session, user)
    settings_id = uuid4()
    warning = await record_accounting_method_correction(session, company_id, user.id, Log(), self.CORRECTION, settings_id, pending_operation_id="op-1")
    assert warning is None
    row = (await session.execute(text("SELECT * FROM audit_log WHERE company_id = :c AND action = 'GUARD_BYPASSED'"), {"c": company_id})).mappings().one()
    assert (row["user_id"], row["table_name"], row["record_id"]) == (user.id, "company_settings", settings_id)
    old_state = row["old_state"] if isinstance(row["old_state"], dict) else json.loads(row["old_state"])
    new_state = row["new_state"] if isinstance(row["new_state"], dict) else json.loads(row["new_state"])
    assert old_state == {"accounting_method": "accrual"}
    assert {k: new_state[k] for k in ("guard", "to", "reason", "posted_entries", "pending_operation_id")} == {
      "guard": ACCOUNTING_METHOD_MID_YEAR_GUARD,
      "to": "cash",
      "reason": REASON,
      "posted_entries": 112,
      "pending_operation_id": "op-1",
    }

  async def test_answers_a_warning_never_a_throw_when_the_row_cannot_be_written(self, session: AsyncSession, user: User) -> None:
    log = Log()
    # No such company: the audit_log foreign key refuses the row.
    warning = await record_accounting_method_correction(session, uuid4(), user.id, log, self.CORRECTION, None)
    assert warning is not None
    assert warning["code"] == "ACCOUNTING_METHOD_CORRECTION_NOT_RECORDED"
    assert log.errors
