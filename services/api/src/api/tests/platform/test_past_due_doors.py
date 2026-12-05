"""Port of src/lib/dates/__tests__/past-due-doors.test.ts: an invoice is past due only from the Swedish day after its
due date. The same three moments through every door: daytime on the due date, the UTC midnight that opens it, and the
first night hours of the next Swedish day.

The TS faked Date; here `clock.at(instant)` makes every loaded `today_iso_stockholm` (api.common.dates and each module
that imported it by name) answer the Swedish day of that instant, and the doors that take a `now` get the instant.
The two storno doors run against real rows (the payment-sync fixtures), where the TS queued Supabase answers.

Each door waits for its subject at the f55bc8614 pin: iso.ts (platform.delta.04), payment-sync.ts (bookkeeping's
delta) and the supplier-invoice manage port (purchasing's delta) are behind_pin where the previous pin answers
otherwise (isOverduePayable already compares Swedish days); the overdue,
kundförlust, calendar and reskontra subjects are unported (needs_stub). tests.csv counts 6 cases: the two it.each
over the six doors are not counted there; every one of the 8 TS cases has its counterpart.
"""

import sys
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from api.common import dates
from api.tests.bookkeeping.test_payment_sync import _owners, books, customer_invoice, entry_ref, payment_entry, payment_row, row, supplier_invoice  # noqa: F401
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

DUE = "2026-11-02"
ON_THE_DUE_DATE = ["2026-11-02T00:30:00Z", "2026-11-02T10:00:00Z"]
# 00:30 on 3 November in Sweden, still the due date in UTC.
THE_NIGHT_AFTER = "2026-11-02T23:30:00Z"

ISO_AT_PIN = behind_pin("files", "src/lib/dates/iso.ts", "isPastDue")
PAYMENT_SYNC_AT_PIN = behind_pin("files", "src/lib/bookkeeping/payment-sync.ts", "a storno's overdue status from the Swedish day")
MANAGE_AT_PIN = behind_pin("files", "src/lib/supplier-invoices/manage.ts", "restoredAfterUncredit from the Swedish day")


def _instant(iso: str) -> datetime:
  return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)


class Clock:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.monkeypatch = monkeypatch
    self.original = dates.today_iso_stockholm
    self.now: datetime | None = None

  def at(self, instant: str) -> None:
    self.now = _instant(instant)
    original, now = self.original, self.now

    def today_iso_stockholm(at: datetime | None = None) -> str:
      return original(at or now)

    for module in list(sys.modules.values()):
      if getattr(module, "__name__", "").startswith("api.") and getattr(module, "today_iso_stockholm", None) is original:
        self.monkeypatch.setattr(module, "today_iso_stockholm", today_iso_stockholm)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[Clock]:
  yield Clock(monkeypatch)


async def _status_after_storno(session: AsyncSession, source_type: str, table: str) -> Any:
  from api.bookkeeping.payment_sync import sync_invoice_status_from_payment_entry

  s = await books(session)
  make = supplier_invoice if table == "supplier_invoices" else customer_invoice
  invoice = await make(session, s, total=1000, paid_amount=1000, due_date=datetime.fromisoformat(DUE).date())
  je = await payment_entry(session, s, source_type, invoice)
  await payment_row(session, s, "supplier_invoice_payments" if table == "supplier_invoices" else "invoice_payments", invoice, 1000, je)
  await sync_invoice_status_from_payment_entry(session, s.company_id, entry_ref(je, source_type, invoice))
  return (await row(session, table, invoice, "status"))["status"]


type Door = Callable[[AsyncSession, Clock], Awaitable[bool]]


async def _is_past_due(session: AsyncSession, clock: Clock) -> bool:
  return dates.is_past_due(DUE, dates.today_iso_stockholm(clock.now))  # type: ignore[attr-defined]


async def _is_invoice_overdue(session: AsyncSession, clock: Clock) -> bool:
  from api.invoices.overdue import is_invoice_overdue

  return is_invoice_overdue({"status": "sent", "due_date": DUE, "remaining_amount": 100}, dates.today_iso_stockholm(clock.now))


async def _is_overdue_payable(session: AsyncSession, clock: Clock) -> bool:
  from api.supplier_invoices.lifecycle import is_overdue_payable

  return is_overdue_payable({"due_date": DUE, "remaining_amount": 100}, dates.today_iso_stockholm(clock.now))


async def _uncredit(session: AsyncSession, clock: Clock) -> bool:
  from api.supplier_invoices.manage import restored_after_uncredit

  original = {"total": 100, "due_date": DUE, "registration_journal_entry_id": "je-1"}
  return restored_after_uncredit(original, [], clock.now)["status"] == "overdue"


async def _supplier_storno(session: AsyncSession, clock: Clock) -> bool:
  return await _status_after_storno(session, "supplier_invoice_paid", "supplier_invoices") == "overdue"


async def _customer_storno(session: AsyncSession, clock: Clock) -> bool:
  return await _status_after_storno(session, "invoice_paid", "invoices") == "overdue"


# Each door's answer to "is it past due?" with the clock where the test put it, and what its subject waits for on the
# due date and the night after. The previous pin read the UTC instant (`new Date(due) < new Date()`), which already
# says past due the night after: only the due-date cases wait for those subjects.
DOORS: list[tuple[str, Door, list[pytest.MarkDecorator], list[pytest.MarkDecorator]]] = [
  ("isPastDue", _is_past_due, [ISO_AT_PIN], [ISO_AT_PIN]),
  (
    "isInvoiceOverdue",
    _is_invoice_overdue,
    [pytest.mark.needs_stub("api.invoices.overdue.is_invoice_overdue")],
    [pytest.mark.needs_stub("api.invoices.overdue.is_invoice_overdue")],
  ),
  ("isOverduePayable", _is_overdue_payable, [], []),
  ("the uncredit of a supplier invoice", _uncredit, [MANAGE_AT_PIN], []),
  ("a supplier payment storno", _supplier_storno, [PAYMENT_SYNC_AT_PIN], []),
  ("a customer payment storno", _customer_storno, [PAYMENT_SYNC_AT_PIN], []),
]


def _doors(instants: list[str] | None = None) -> list[Any]:
  if instants is None:
    return [pytest.param(door, id=name, marks=night) for name, door, _, night in DOORS]
  return [pytest.param(instant, door, id=f"{instant}-{name}", marks=due) for instant in instants for name, door, due, _ in DOORS]


@pytest.mark.asyncio
class TestOnTheDueDate:
  @pytest.mark.parametrize(("instant", "door"), _doors(ON_THE_DUE_DATE))
  async def test_says_on_time(self, session: AsyncSession, clock: Clock, instant: str, door: Door) -> None:
    clock.at(instant)
    assert dates.today_iso_stockholm(clock.now) == DUE
    assert await door(session, clock) is False


@pytest.mark.asyncio
class TestTheNightAfterTheSwedishDayHasMovedOnAndUtcHasNot:
  @pytest.mark.parametrize("door", _doors())
  async def test_says_past_due(self, session: AsyncSession, clock: Clock, door: Door) -> None:
    clock.at(THE_NIGHT_AFTER)
    assert dates.today_iso_stockholm(clock.now) == "2026-11-03"
    assert await door(session, clock) is True


@pytest.mark.needs_stub("api.tax.calendar.is_deadline_overdue")
class TestADeadlineFollowsTheSameTest:
  def test_on_its_day_it_is_not_overdue_the_night_after_it_is(self, clock: Clock) -> None:
    from api.tax.calendar import is_deadline_overdue

    deadline = {"due_date": DUE, "is_completed": False}
    clock.at("2026-11-02T10:00:00Z")
    assert is_deadline_overdue(deadline) is False
    clock.at(THE_NIGHT_AFTER)
    assert is_deadline_overdue(deadline) is True


@pytest.mark.needs_stub("api.invoices.customer_loss.customer_loss_menu_visible")
class TestTheKundforlustMenuReadsTheDateNotAStoredLabel:
  INVOICE = {"status": "overdue", "currency": "SEK", "remaining_amount": 100, "document_type": "invoice", "credited_invoice_id": None}

  def test_a_stored_overdue_with_a_due_date_moved_ahead_is_not_overdue(self) -> None:
    from api.invoices.customer_loss import customer_loss_menu_visible

    assert customer_loss_menu_visible({**self.INVOICE, "due_date": "2026-12-01"}, None, "2026-11-01") is False

  def test_on_the_due_date_the_menu_stays_away_the_day_after_it_shows(self) -> None:
    from api.invoices.customer_loss import customer_loss_menu_visible

    sent = {**self.INVOICE, "status": "sent", "due_date": DUE}
    assert customer_loss_menu_visible(sent, None, DUE) is False
    assert customer_loss_menu_visible(sent, None, "2026-11-03") is True


async def _open_customer_invoice(session: AsyncSession) -> Any:
  s = await books(session)
  await customer_invoice(session, s, total=1000, paid_amount=0, status="sent", remaining_amount=1000, due_date=datetime.fromisoformat(DUE).date())
  return s


async def _open_supplier_invoice(session: AsyncSession) -> Any:
  s = await books(session)
  await supplier_invoice(session, s, total=1000, paid_amount=0, status="approved", remaining_amount=1000, due_date=datetime.fromisoformat(DUE).date())
  return s


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.reports.ledgers.generate_ar_ledger")
class TestTheLiveReskontraAgesFromTheSwedishDay:
  async def test_kundreskontra_the_day_after_the_due_date_is_day_one(self, session: AsyncSession, clock: Clock) -> None:
    from api.reports.ledgers import generate_ar_ledger

    s = await _open_customer_invoice(session)
    clock.at(THE_NIGHT_AFTER)
    report = await generate_ar_ledger(session, s.company_id)
    assert report["entries"][0]["days_1_30"] == 1000
    assert report["entries"][0]["invoices"][0]["days_overdue"] == 1

  async def test_kundreskontra_on_the_due_date_it_is_current(self, session: AsyncSession, clock: Clock) -> None:
    from api.reports.ledgers import generate_ar_ledger

    s = await _open_customer_invoice(session)
    clock.at("2026-11-02T22:30:00Z")
    report = await generate_ar_ledger(session, s.company_id)
    assert report["entries"][0]["current"] == 1000

  @pytest.mark.needs_stub("api.reports.ledgers.generate_supplier_ledger")
  async def test_leverantorsreskontra_the_day_after_the_due_date_is_day_one(self, session: AsyncSession, clock: Clock) -> None:
    from api.reports.ledgers import generate_supplier_ledger

    s = await _open_supplier_invoice(session)
    clock.at(THE_NIGHT_AFTER)
    report = await generate_supplier_ledger(session, s.company_id, include_invoices=True)
    assert report["entries"][0]["days_1_30"] == 1000
    assert report["entries"][0]["invoices"][0]["days_overdue"] == 1
