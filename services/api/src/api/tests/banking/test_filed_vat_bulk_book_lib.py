"""Port of src/lib/transactions/__tests__/filed-vat-bulk-book.test.ts (12): the question before a new
samlingsverifikat dated in a filed momsperiod. A link asks nothing, the cheap date question comes first, the booking's
own dry run runs only for rows dated in a filed period, and the VAT block's check is asked about the lines that dry
run built. The four leaves are replaced and recorded, as the TS mocked them; the rows are database rows.
"""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.cash_accounts.manage import CashAccountOperationContext
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.public_v1 import service as public_v1
from api.tests.banking.conftest import insert_transaction, replica
from api.transactions import bulk_book
from api.transactions.filed_vat_bulk_book import filed_period_bulk_book_warning
from api.vat import service as vat
from api.vat import voucher_filed_period_warning
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILED = "2026-09-27"
Q3 = {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-11"}
LINES = [
  {"account_number": "6540", "debit_amount": Decimal(800), "credit_amount": Decimal(0), "currency": "SEK"},
  {"account_number": "2641", "debit_amount": Decimal(200), "credit_amount": Decimal(0), "currency": "SEK"},
  {"account_number": "1930", "debit_amount": Decimal(0), "credit_amount": Decimal(1000), "currency": "SEK"},
]
WARNING = {"code": "VAT_PERIOD_ALREADY_FILED", "message_sv": "sv", "message_en": "en", "details": {}}


class Log:
  def __init__(self) -> None:
    self.warnings: list[dict[str, Any]] = []

  def warning(self, _message: str, **fields: Any) -> None:
    self.warnings.append(fields)


class Leaves:
  """Each leaf's recorded calls and its answer; an exception as the answer is raised."""

  def __init__(self) -> None:
    self.calls: dict[str, list[Any]] = {"filed": [], "lock": [], "dry_run": [], "check": []}
    self.answers: dict[str, Any] = {
      "filed": {FILED: Q3},
      "lock": {"locked": False},
      "dry_run": OperationOutcome(ok=True, dry_run=True, preview={"mode": "create_new", "tx_date": FILED, "lines": LINES}),
      "check": WARNING,
    }

  def answer(self, name: str, call: Any) -> Any:
    self.calls[name].append(call)
    if isinstance(self.answers[name], Exception):
      raise self.answers[name]
    return self.answers[name]


@pytest.fixture
def leaves(monkeypatch: pytest.MonkeyPatch) -> Leaves:
  s = Leaves()

  async def filed(session: Any, company_id: Any, dates: list[str]) -> Any:
    found = s.answer("filed", dates)
    return {d: found[d] for d in dates if d in found}

  async def lock(session: Any, company_id: Any, day: str) -> Any:
    return s.answer("lock", (company_id, day))

  async def dry_run(session: Any, company_id: Any, user_id: Any, log: Any, body: Any, *, dry_run: bool = False) -> Any:
    return s.answer("dry_run", (company_id, user_id, body, dry_run))

  async def check(session: Any, company_id: Any, entry: Any, subject: str) -> Any:
    return s.answer("check", (company_id, entry, subject))

  monkeypatch.setattr(vat, "filed_vat_periods_of_dates", filed)
  monkeypatch.setattr(public_v1, "check_period_lock", lock)
  monkeypatch.setattr(bulk_book, "bulk_book_transactions", dry_run)
  monkeypatch.setattr(voucher_filed_period_warning, "filed_period_voucher_warning", check)
  return s


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> CashAccountOperationContext:
  return CashAccountOperationContext(session=session, company_id=company, user_id=user.id, log=Log())


async def body(ctx: CashAccountOperationContext, *days: str) -> dict[str, Any]:
  async with replica(ctx.session):
    ids = [str(await insert_transaction(ctx.session, ctx.company_id, ctx.user_id, tx_date=date.fromisoformat(day))) for day in days]
  return {"tx_ids": ids, "template_id": "tpl-1", "mode": "sum_per_account", "entry_description": "Kortköp"}


class TestFiledPeriodBulkBookWarning:
  async def test_asks_about_the_lines_the_samlingsverifikat_would_post_on_the_rows_date_as_a_booking(
    self, ctx: CashAccountOperationContext, leaves: Leaves
  ) -> None:
    rows = await body(ctx, FILED, FILED)
    assert await filed_period_bulk_book_warning(ctx, rows) is WARNING
    assert leaves.calls["dry_run"] == [(ctx.company_id, ctx.user_id, rows, True)]
    lines = [
      {"account_number": "6540", "debit_amount": 800, "credit_amount": 0},
      {"account_number": "2641", "debit_amount": 200, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000},
    ]
    assert leaves.calls["check"] == [(ctx.company_id, {"entry_date": FILED, "lines": lines}, "booking")]

  async def test_asks_nothing_about_rows_linked_to_a_verifikat_already_posted_and_reads_nothing(self, ctx: CashAccountOperationContext, leaves: Leaves) -> None:
    # No session at all: a read would raise and be logged.
    ctx = replace(ctx, session=None)  # type: ignore[arg-type]
    assert await filed_period_bulk_book_warning(ctx, {"tx_ids": ["t"], "existing_journal_entry_id": "je-1"}) is None
    assert (leaves.calls["filed"], leaves.calls["dry_run"], ctx.log.warnings) == ([], [], [])

  async def test_pays_for_no_dry_run_when_the_rows_are_dated_in_no_filed_period(self, ctx: CashAccountOperationContext, leaves: Leaves) -> None:
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, "2026-10-20", "2026-10-20")) is None
    assert (leaves.calls["filed"], leaves.calls["dry_run"], leaves.calls["check"]) == ([["2026-10-20"]], [], [])

  async def test_asks_nothing_about_rows_of_several_dates_the_booking_itself_refuses_them(self, ctx: CashAccountOperationContext, leaves: Leaves) -> None:
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, FILED, "2026-09-28")) is None
    assert (leaves.calls["filed"], leaves.calls["dry_run"]) == ([], [])

  async def test_asks_nothing_about_a_filed_period_that_is_also_locked_and_no_dry_run_is_paid_for(
    self, ctx: CashAccountOperationContext, leaves: Leaves
  ) -> None:
    leaves.answers["lock"] = {"locked": True, "reason": "company_lock_date_covers"}
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, FILED)) is None
    assert (leaves.calls["lock"], leaves.calls["dry_run"], ctx.log.warnings) == ([(ctx.company_id, FILED)], [], [])

  async def test_logs_a_dry_run_that_failed_on_a_read_which_would_otherwise_let_the_booking_through_unasked_and_unseen(
    self, ctx: CashAccountOperationContext, leaves: Leaves
  ) -> None:
    leaves.answers["dry_run"] = OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=RuntimeError("cash accounts unreadable"))
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, FILED)) is None
    assert ctx.log.warnings == [{"txCount": 1, "error": "cash accounts unreadable"}]

  async def test_asks_nothing_when_the_booking_would_be_refused_the_booking_says_why(self, ctx: CashAccountOperationContext, leaves: Leaves) -> None:
    leaves.answers["dry_run"] = OperationOutcome(ok=False, code="TRANSACTION_BOOK_POSSIBLE_DUPLICATE")
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, FILED)) is None
    # An ordinary refusal is the booking's to tell, not a failed check.
    assert (leaves.calls["check"], ctx.log.warnings) == ([], [])

  async def test_asks_nothing_when_the_dry_run_states_no_lines(self, ctx: CashAccountOperationContext, leaves: Leaves) -> None:
    leaves.answers["dry_run"] = OperationOutcome(ok=True, dry_run=True, preview={"mode": "create_new", "lines": []})
    assert await filed_period_bulk_book_warning(ctx, await body(ctx, FILED)) is None
    assert leaves.calls["check"] == []

  @pytest.mark.parametrize("failing", ["rows", "filed", "lock", "dry_run", "check"])
  async def test_never_stops_a_booking_when_a_read_or_check_fails_logged_no_warning(
    self, ctx: CashAccountOperationContext, leaves: Leaves, failing: str
  ) -> None:
    rows = await body(ctx, FILED)
    if failing == "rows":
      await ctx.session.execute(text("ALTER TABLE transactions RENAME COLUMN date TO date_gone"))
    else:
      leaves.answers[failing] = RuntimeError("boom")
    assert await filed_period_bulk_book_warning(ctx, rows) is None
    assert len(ctx.log.warnings) == 1
    # The transaction the booking continues on is usable.
    assert (await ctx.session.execute(text("SELECT 1"))).scalar_one() == 1
