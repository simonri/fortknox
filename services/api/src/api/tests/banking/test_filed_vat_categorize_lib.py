"""Port of src/lib/transactions/__tests__/filed-vat-categorize.test.ts (9): the question before a category booking of a
bank row in a filed momsperiod. The cheap date question comes first, the booking's own dry run runs only for a row dated
in a filed period, and the VAT block's check is asked about the lines that dry run built. The leaves are replaced and
recorded, as the TS mocked them; the rows are database rows.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.banking.ingest_world import statements
from api.tests.tenancy.conftest import make_company
from api.transactions import categorize_core
from api.transactions.filed_vat_categorize import filed_period_categorize_warning, transactions_in_filed_vat_periods
from api.vat import service as vat
from api.vat import voucher_filed_period_warning
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FILED = "2026-09-27"
Q3 = {"tax_period": "2026-Q3", "period_start": "2026-07-01", "period_end": "2026-09-30", "filed_on": "2026-11-11"}
BOOKING = {"is_business": True, "category": "expense_software"}
LINES = [
  {"account_number": "6540", "debit_amount": Decimal(400), "credit_amount": Decimal(0), "line_description": "Loopia"},
  {"account_number": "2641", "debit_amount": Decimal(100), "credit_amount": Decimal(0)},
  {"account_number": "1930", "debit_amount": Decimal(0), "credit_amount": Decimal(500)},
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
    self.calls: dict[str, list[Any]] = {"filed": [], "dry_run": [], "check": []}
    self.answers: dict[str, Any] = {
      "filed": {FILED: Q3},
      "dry_run": {"ok": True, "dryRun": True, "preview": {"lines": LINES, "would_create_journal_entry": True}},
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

  async def filed(_session: Any, _company_id: Any, dates: list[str]) -> Any:
    found = s.answer("filed", dates)
    return {d: found[d] for d in dates if d in found}

  async def dry_run(_session: Any, user_id: Any, company_id: Any, tx_id: Any, booking: Any, **options: Any) -> Any:
    return s.answer("dry_run", ((user_id, company_id, tx_id, booking), options))

  async def check(_session: Any, company_id: Any, entry: Any, subject: str) -> Any:
    return s.answer("check", (company_id, entry, subject))

  monkeypatch.setattr(vat, "filed_vat_periods_of_dates", filed)
  monkeypatch.setattr(categorize_core, "categorize_transaction", dry_run)
  monkeypatch.setattr(voucher_filed_period_warning, "filed_period_voucher_warning", check)
  return s


@pytest.fixture
def log() -> Log:
  return Log()


async def row(session: AsyncSession, company: UUID, user: User, day: str = FILED) -> str:
  async with replica(session):
    return str(await insert_transaction(session, company, user.id, amount=Decimal(-500), tx_date=date.fromisoformat(day)))


class TestFiledPeriodCategorizeWarning:
  @pytest.fixture
  def ask(self, session: AsyncSession, company: UUID, user: User, log: Log) -> Any:
    async def ask(tx_id: str, **options: Any) -> Any:
      return await filed_period_categorize_warning(session, user.id, company, tx_id, BOOKING, **{"on_booked": "update_flags", **options}, log=log)

    return ask

  async def test_asks_about_the_lines_the_booking_would_post_on_the_rows_own_date_as_a_bank_row(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    t = await row(session, company, user)
    assert await ask(t) is WARNING
    assert leaves.calls["dry_run"] == [((user.id, company, t, BOOKING), {"on_booked": "update_flags", "dry_run": True, "log": log})]
    lines = [{k: ln[k] for k in ("account_number", "debit_amount", "credit_amount")} for ln in LINES]
    assert leaves.calls["check"] == [(company, {"entry_date": FILED, "lines": lines}, "bank_row")]

  async def test_builds_the_lines_as_a_selection_would_book_them_when_the_row_is_one_of_a_selection(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    await ask(await row(session, company, user), without_review=True)
    [(_, options)] = leaves.calls["dry_run"]
    assert options == {"on_booked": "update_flags", "without_review": True, "dry_run": True, "log": log}

  async def test_builds_the_lines_with_the_booking_options_it_is_handed_and_speaks_of_what_it_is_told_to(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    given = {
      "on_booked": "refuse",
      "exclude": {"exclude_transaction_ids": ["tx-0"], "exclude_journal_entry_ids": ["je-0"]},
      "load_chart": object(),
      "invoice_match_intercept": False,
      "without_review": True,
    }
    await ask(await row(session, company, user), subject="booking", **given)
    [(_, options)] = leaves.calls["dry_run"]
    assert options == {**given, "dry_run": True, "log": log}
    [(_, entry, subject)] = leaves.calls["check"]
    assert (entry["entry_date"], subject) == (FILED, "booking")

  async def test_pays_for_no_dry_run_when_the_row_is_dated_in_no_filed_period(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves
  ) -> None:
    assert await ask(await row(session, company, user, "2026-10-20")) is None
    assert (leaves.calls["filed"], leaves.calls["dry_run"], leaves.calls["check"]) == ([["2026-10-20"]], [], [])

  @pytest.mark.parametrize(
    "outcome",
    [
      {"ok": False, "code": "TX_CATEGORIZE_SUGGEST_SI_MATCH"},
      {"ok": True, "dryRun": True, "preview": {"lines": LINES, "would_create_journal_entry": False}},
    ],
    ids=["refused", "posts-nothing"],
  )
  async def test_asks_nothing_when_the_booking_would_be_refused_or_would_post_nothing(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log, outcome: dict[str, Any]
  ) -> None:
    leaves.answers["dry_run"] = outcome
    assert await ask(await row(session, company, user)) is None
    assert (len(leaves.calls["dry_run"]), leaves.calls["check"], log.warnings) == (1, [], [])

  async def test_asks_nothing_of_a_row_that_is_not_there_or_is_another_companys(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves
  ) -> None:
    assert await ask(str(uuid4())) is None
    other = await make_company(session, user, name="Annat AB", active=False)
    assert await ask(await row(session, other, user)) is None
    assert (leaves.calls["filed"], leaves.calls["dry_run"]) == ([], [])

  async def test_never_stops_a_booking_when_the_check_cannot_be_made(
    self, ask: Any, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    # The row cannot be read: an id the database refuses.
    assert await ask("tx-1") is None
    t = await row(session, company, user)
    for leaf in ("filed", "dry_run", "check"):
      answer, leaves.answers[leaf] = leaves.answers[leaf], RuntimeError("unavailable")
      assert await ask(t) is None
      leaves.answers[leaf] = answer
    assert len(log.warnings) == 4
    assert await ask(t) is WARNING


class TestTransactionsInFiledVatPeriods:
  async def test_names_the_rows_dated_in_a_filed_period_from_one_read_of_their_dates(
    self, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    other = await make_company(session, user, name="Annat AB", active=False)
    inside, outside, foreign = await row(session, company, user), await row(session, company, user, "2026-10-05"), await row(session, other, user)
    async with statements(session) as seen:
      assert await transactions_in_filed_vat_periods(session, company, [inside, outside, foreign], log) == {inside}
    assert len([s for s in seen if "FROM transactions" in s]) == 1

  async def test_reads_nothing_for_no_rows_and_names_none_when_a_read_fails(
    self, session: AsyncSession, company: UUID, user: User, leaves: Leaves, log: Log
  ) -> None:
    async with statements(session) as seen:
      assert await transactions_in_filed_vat_periods(session, company, [], log) == set()
    assert (seen, leaves.calls["filed"]) == ([], [])
    t = await row(session, company, user)
    leaves.answers["filed"] = RuntimeError("deadlines unreadable")
    assert await transactions_in_filed_vat_periods(session, company, [t], log) == set()
    assert len(log.warnings) == 1
