"""Ports of src/lib/payments/orders/__tests__/auto-settle.test.ts (23), skattekonto-settlement.test.ts (3) and the database half of
link-by-debit.test.ts (11 of its 19; the pure half is test_payments_order_debit_match.py): settling and linking a bank payment order by
its own debit (api.transactions.payments.order_auto_settle), against the migrated database and its settlement trigger. Every refusal is
a refusal, never a raise.

`booking` replaces bookSupplierBankMatch by the payment row it writes; `ledger` lets it run through the real engine. One of the TS's
cases has no counterpart: a service writer that cannot be made (Fortknox has one session, DECISIONS banking.delta.18)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import TargetPeriodLockedError
from api.common.db import ActorType, DBContext, set_session_context
from api.invoices import service as invoices_service
from api.models.user import User
from api.supplier_invoices import registration_first
from api.tests.banking.categorize_fakes import posted_entry, set_settings
from api.tests.banking.conftest import insert_transaction, refuse, replica
from api.tests.banking.ingest_world import IngestLog, failing_statement
from api.tests.bookkeeping.booking_review_rows import insert_rule
from api.tests.fixtures.payment_orders import DEBTOR_IBAN, CreatedOrder, InvoiceWorld, create_order, insert_supplier_payment, move_order, read_order
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.transactions.ingest_matcher import IngestBatch, IngestClaims, IngestPools, IngestResult, IngestRow
from api.transactions.payments import order_auto_settle
from api.transactions.payments.order_auto_settle import link_order_to_debit, load_open_payment_orders, settle_order_with_debit
from api.transactions.payments.order_debit_match import debit_of_transaction, find_order_for_debit, is_debit_linkable_order, is_debit_settleable_order
from api.transactions.payments.order_ingest_matcher import PAYMENT_ORDER_INGEST_MATCHER
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

AMOUNT = "737.5"
# Accounted's service client: the v1 API, the MCP server and a cron. A key's session carries its owner.
SERVICE_CALLERS: list[ActorType] = ["api_key", "mcp_oauth", "cron"]
DAY, NEXT_DAY = date(2026, 3, 16), date(2026, 3, 17)


@asynccontextmanager
async def lost_update(session: AsyncSession, table: str) -> AsyncIterator[None]:
  """Every update of `table` finds no row, as a compare-and-set another writer won."""
  fn = f"lost_{uuid4().hex[:12]}"
  await session.execute(text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$"))
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {fn}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER {fn} ON {table}"))
    await session.execute(text(f"DROP FUNCTION {fn}()"))


class World:
  def __init__(self, session: AsyncSession, invoice: InvoiceWorld, user: User) -> None:
    self.session, self.invoice, self.user = session, invoice, user
    self.company = invoice.company_id
    self.log = IngestLog([])
    self.booked: list[dict[str, Any]] = []
    self.period: UUID | None = None
    self.pays: Any = AMOUNT  # what the replaced booking writes on its payment row

  async def act_as(self, actor_type: ActorType) -> None:
    await set_session_context(self.session, DBContext(user_id=self.user.id, company_id=self.company, actor_type=actor_type))

  async def order(self, status: Any = "accepted") -> CreatedOrder:
    order = await create_order(self.session, self.invoice, AMOUNT)
    await move_order(self.session, order.id, status)
    return order

  async def debit(self, amount: Any = AMOUNT, day: date = DAY, **columns: Any) -> UUID:
    """A debit a bank feed delivered."""
    values = {"cash_account_id": self.invoice.cash_account_id, "import_source": "open_payments", **columns}
    return await insert_transaction(self.session, self.company, self.user.id, amount=-Decimal(amount), tx_date=day, **values)

  async def settle(self, order: CreatedOrder, debit: UUID, basis: str = "payee") -> dict[str, Any]:
    args = {"order": {"id": str(order.id), "company_id": str(self.company)}, "transaction": {"id": str(debit)}}
    return await settle_order_with_debit(self.session, {**args, "confidence": 0.98, "basis": basis, "log": self.log})

  async def link(self, order_id: UUID, debit: UUID) -> dict[str, Any]:
    args = {"order": {"id": str(order_id), "company_id": str(self.company)}, "transaction": {"id": str(debit)}}
    return await link_order_to_debit(self.session, {**args, "basis": "payee", "log": self.log})

  async def ingest(self, debit: UUID) -> tuple[str, IngestBatch]:
    """The debit's turn in the payment-order pass of a poll or a file import."""
    [tx] = (await self.session.execute(text("SELECT * FROM transactions WHERE id = :t"), {"t": debit})).mappings().all()
    batch = IngestBatch(
      session=self.session,
      company_id=self.company,
      user_id=self.user.id,
      options={},
      log=self.log,
      result=cast(IngestResult, {"auto_matched_invoices": 0}),
      claims=IngestClaims(),
      pools=IngestPools(customer_invoices=AsyncMock(), supplier_invoices=[]),
      update_transaction=AsyncMock(return_value=None),
      log_match=AsyncMock(),
    )
    matcher = PAYMENT_ORDER_INGEST_MATCHER
    assert matcher.prepare is not None
    row = pg_row(tx)
    raw = {key: row[key] for key in ("date", "amount", "description", "currency")}
    outcome = await matcher.match(batch, await matcher.prepare(batch), IngestRow(tx=row, raw=raw, reread=False))
    return outcome, batch

  async def nothing_booked(self) -> None:
    """No payment row, the invoice as it was, and no verifikat but the ones the case wrote (2020's and `voucher`'s)."""
    assert self.booked == []
    assert await self.session.scalar(text("SELECT count(*) FROM supplier_invoice_payments WHERE company_id = :c"), {"c": self.company}) == 0
    paid = await self.session.scalar(text("SELECT payment_journal_entry_id FROM supplier_invoices WHERE id = :i"), {"i": self.invoice.invoice_id})
    assert paid is None

  async def set_invoice(self, **columns: Any) -> None:
    async with replica(self.session):
      sets = ", ".join(f"{key} = :{key}" for key in columns)
      await self.session.execute(text(f"UPDATE supplier_invoices SET {sets} WHERE id = :i"), {**columns, "i": self.invoice.invoice_id})

  async def matched(self, order_id: UUID) -> list[dict[str, Any]]:
    rows = await self.session.execute(
      text("SELECT from_status, to_status, detail FROM payment_order_events WHERE payment_order_id = :o AND event_type = 'matched'"), {"o": order_id}
    )
    return [dict(row) for row in rows.mappings()]

  async def tax_order(self, *, signed: bool = True, day: date = DAY) -> UUID:
    """The skattekonto order the bank still answers RCVD for, in a signing BankID finished (or did not)."""
    batch = uuid4()
    await self.session.execute(
      text("""
        INSERT INTO payment_order_batches (id, company_id, user_id, provider, signing_target, status, signed_at, order_count, total_amount, currency)
        VALUES (:id, :c, :u, 'open_payments', 'payment', :status, :signed, 1, 12345, 'SEK')
      """),
      {
        "id": batch,
        "c": self.company,
        "u": self.user.id,
        "status": "signed" if signed else "awaiting_signature",
        "signed": datetime(2026, 3, 15, 17, 9, tzinfo=UTC) if signed else None,
      },
    )
    order_id = (
      await self.session.execute(
        text("""
          INSERT INTO payment_orders (
            company_id, user_id, purpose, status, amount, currency, requested_execution_date, cash_account_id, debtor_snapshot,
            payee_type, payee_bankgiro, payee_name, payee_source, reference_type, reference, idempotency_key)
          VALUES (:c, :u, 'skattekonto', 'draft', 12345, 'SEK', :day, :cash, CAST(:debtor AS jsonb),
                  'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'ocr', '1655446688087', :key)
          RETURNING id
        """),
        {
          "c": self.company,
          "u": self.user.id,
          "day": day,
          "cash": self.invoice.cash_account_id,
          "debtor": f'{{"iban": "{DEBTOR_IBAN}", "bic": "ESSESESS", "currency": "SEK"}}',
          "key": str(uuid4()),
        },
      )
    ).scalar_one()
    await self.session.execute(text("UPDATE payment_orders SET status = 'approved' WHERE id = :o"), {"o": order_id})
    await self.session.execute(
      text(
        """UPDATE payment_orders SET status = 'submitted', batch_id = :b, provider = 'open_payments', provider_payment_id = 'pay-tax-1',
                  submitted_at = now() WHERE id = :o"""
      ),
      {"b": batch, "o": order_id},
    )
    await self.session.execute(text("UPDATE payment_orders SET status = 'awaiting_signature' WHERE id = :o"), {"o": order_id})
    return order_id


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User) -> World:
  from api.tests.fixtures.payment_orders import seed_supplier_invoice
  from api.tests.fixtures.pg import Seeded

  registration = await posted_entry(session, company, user, [("6110", 590, 0), ("2641", 147.5, 0), ("2440", 0, 737.5)])
  invoice = await seed_supplier_invoice(session, AMOUNT, Seeded(company_id=company, user_id=user.id, fiscal_period_id=uuid4()))
  await session.execute(text("UPDATE supplier_invoices SET registration_journal_entry_id = :e WHERE id = :i"), {"e": registration, "i": invoice.invoice_id})
  return World(session, invoice, user)


@pytest.fixture
def booking(world: World, monkeypatch: pytest.MonkeyPatch) -> World:
  """bookSupplierBankMatch replaced by the payment row it writes, which is what the settlement trigger and the link read."""

  async def book(session: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    world.booked.append(args)
    await insert_supplier_payment(session, world.invoice, world.pays, UUID(args["transaction"]["id"]))
    return {"ok": True, "journalEntryId": "je-1"}

  monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", book)
  return world


@pytest_asyncio.fixture
async def ledger(world: World) -> World:
  """The real booking: faktureringsmetoden, an open 2026 and the accounts the clearing verifikat uses."""
  await set_settings(world.session, world.company, accounting_method="accrual")
  world.period = await insert_period(world.session, world.company, world.user.id)
  for account in ("1930", "2440"):
    await insert_account(world.session, world.company, world.user.id, account)
  return world


class TestSettleOrderWithDebit:
  async def test_books_the_debit_against_the_orders_invoice_through_the_real_engine(self, ledger: World) -> None:
    world = ledger
    order, debit = await world.order(), await world.debit()
    settled = await world.settle(order, debit)
    assert (settled["ok"], settled.get("linkedBy")) == (True, "debit"), (settled, world.log.lines)
    lines = await world.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY account_number"),
      {"e": settled["journalEntryId"]},
    )
    assert [(a, float(d), float(c)) for a, d, c in lines] == [("1930", 0.0, 737.5), ("2440", 737.5, 0.0)]
    status = await world.session.scalar(text("SELECT status FROM supplier_invoices WHERE id = :i"), {"i": world.invoice.invoice_id})
    assert status == "paid"
    # The same debit again: the order is settled, nothing is booked twice.
    assert (await world.settle(order, debit))["reason"] == "order_not_open"

  async def test_books_as_the_person_who_approved_with_the_rule_as_the_basis_and_the_trigger_settles_an_executed_order(self, booking: World) -> None:
    order, debit = await booking.order("executed"), await booking.debit()
    settled = await booking.settle(order, debit)
    assert settled == {"ok": True, "journalEntryId": "je-1", "orderLinked": True, "linkedBy": "trigger"}
    [args] = booking.booked
    assert args["userId"] == str(booking.user.id)
    assert args["match"] == {
      "action": "auto_matched",
      "method": "payment_order",
      "confidence": 0.98,
      "newState": {"payment_order_id": str(order.id), "confidence": 0.98, "matched_by": "payee"},
    }
    assert args["linkBasis"] == {"basis": "rule_counterparty", "evidence": {"rule_id": "payment_order:payee", "score": 0.98}}

  async def test_links_an_order_the_bank_has_not_reported_executed_yet_itself_with_an_event(self, booking: World) -> None:
    order, debit = await booking.order("accepted"), await booking.debit()
    assert (await booking.settle(order, debit))["linkedBy"] == "debit"
    row = await read_order(booking.session, order.id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    assert row["executed_at"] is not None
    [event] = await booking.matched(order.id)
    assert (event["from_status"], event["to_status"]) == ("accepted", "executed")
    assert (event["detail"]["by"], event["detail"]["matched_by"], event["detail"]["transaction_id"]) == ("debit", "payee", str(debit))

  async def test_refuses_what_moved_since_the_match_and_books_nothing(self, booking: World) -> None:
    order = await booking.order()
    assert (await booking.settle(order, await booking.debit(is_ignored=True)))["reason"] == "transaction_not_open"
    apart = await booking.settle(order, await booking.debit("737.51"))
    assert (apart["reason"], apart["details"]) == ("amount_mismatch", {"transaction_amount": -737.51, "order_amount": 737.5})
    await booking.session.execute(text("UPDATE supplier_invoices SET remaining_amount = 700 WHERE id = :i"), {"i": booking.invoice.invoice_id})
    closed = await booking.settle(order, await booking.debit())
    assert (closed["reason"], closed["details"]) == ("invoice_not_matchable", {"invoice_status": "approved", "remaining_amount": 700.0})
    assert booking.booked == []

  async def test_a_booking_refusal_keeps_its_code_and_an_unexpected_failure_is_a_refusal(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    order, debit = await world.order(), await world.debit()

    async def refuses(_session: Any, _args: Any) -> dict[str, Any]:
      return {"ok": False, "code": "PERIOD_LOCKED", "details": {"x": 1}}

    async def fails(session: AsyncSession, _args: Any) -> dict[str, Any]:
      await session.execute(text("SELECT 1 / 0"))
      return {}

    monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", refuses)
    assert await world.settle(order, debit) == {"ok": False, "reason": "booking_failed", "code": "PERIOD_LOCKED", "details": {"x": 1}}
    monkeypatch.setattr(order_auto_settle, "book_supplier_bank_match", fails)
    assert (await world.settle(order, debit))["code"] == "UNEXPECTED_ERROR"
    assert (await read_order(world.session, order.id))["status"] == "accepted"

  async def test_an_order_that_cannot_be_linked_is_an_error_with_its_id_and_the_booking_stands(self, booking: World) -> None:
    order, debit = await booking.order("accepted"), await booking.debit()
    async with refuse(booking.session, "payment_orders", message="link refused"):
      settled = await booking.settle(order, debit)
    assert (settled["ok"], settled["orderLinked"], settled["linkedBy"]) == (True, False, None)
    [line] = [entry for entry in booking.log.lines if entry["level"] == "error"]
    assert (line["orderId"], line["error"]) == (str(order.id), "link refused")
    paid = await booking.session.scalar(text("SELECT count(*) FROM supplier_invoice_payments WHERE transaction_id = :t"), {"t": debit})
    assert paid == 1

  async def test_keeps_the_banks_executed_at_when_it_links_an_executed_order_whose_payment_row_the_trigger_did_not_take(self, booking: World) -> None:
    order, debit = await booking.order("executed"), await booking.debit()
    executed_at = (await read_order(booking.session, order.id))["executed_at"]
    await booking.session.execute(text("SELECT pg_sleep(0.01)"))
    booking.pays = "737.4"  # öre apart
    assert (await booking.settle(order, debit))["linkedBy"] == "debit"
    row = await read_order(booking.session, order.id)
    assert (row["executed_at"], row["matched_transaction_id"]) == (executed_at, debit)

  async def test_refuses_a_debit_booked_or_linked_meanwhile(self, booking: World) -> None:
    order = await booking.order()
    async with replica(booking.session):
      booked, linked = await booking.debit(journal_entry_id=uuid4()), await booking.debit(supplier_invoice_id=uuid4())
    assert [(await booking.settle(order, debit))["reason"] for debit in (booked, linked)] == ["transaction_not_open"] * 2
    await booking.nothing_booked()

  async def test_refuses_a_debit_booked_only_through_a_voucher_link_booking_nothing(self, ledger: World) -> None:
    """accounted#58: the pointer is empty, so the read lets it through; the booking's own gate sees the bank_line link."""
    assert ledger.period is not None
    voucher, _ = await insert_entry(ledger.session, ledger.company, ledger.user.id, ledger.period, [("2440", 737.5, 0), ("1930", 0, 737.5)], voucher_number=40)
    order, debit = await ledger.order(), await ledger.debit()
    async with replica(ledger.session):
      await ledger.session.execute(
        text("""INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
                VALUES (:u, :c, :t, :je, -737.5, 'bank_line')"""),
        {"u": ledger.user.id, "c": ledger.company, "t": debit, "je": voucher},
      )
    assert await ledger.settle(order, debit) == {
      "ok": False,
      "reason": "booking_failed",
      "code": "MATCH_SI_TX_ALREADY_BOOKED",
      "details": {"journal_entry_id": str(voucher), "voucher": "A40", "via": "link", "storno_allowed": False},
    }
    await ledger.nothing_booked()

  async def test_leaves_a_debit_a_verifikat_already_books_to_a_person_no_force_nothing_written(self, ledger: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """accounted#58: booked by hand while the invoice stayed open, the debit must not book it a second time with no one looking. The
    detector is replaced, as in the TS: its supplier reading comes with invoicing.delta.14."""
    candidate = {"journal_entry_id": "je-by-hand", "voucher_label": "A31", "entry_date": "2026-03-16", "amount": 737.5, "amount_verified": True}
    asked: list[Any] = []

    async def detects(_session: AsyncSession, args: Any, opts: Any = None) -> Any:
      asked.append((str(args["companyId"]), str(args["transactionId"]), opts))
      return candidate

    monkeypatch.setattr(invoices_service, "detect_duplicate_payment_voucher", detects)
    order, debit = await ledger.order(), await ledger.debit()
    assert await ledger.settle(order, debit) == {
      "ok": False,
      "reason": "booking_failed",
      "code": "MATCH_SI_POSSIBLE_DUPLICATE",
      "details": {"candidate": candidate},
    }
    assert asked == [(str(ledger.company), str(debit), {"skipClaimed": True})]
    await ledger.nothing_booked()
    assert (await read_order(ledger.session, order.id))["status"] == "accepted"

  async def test_an_end_to_end_match_of_another_amount_stays_a_suggestion_for_a_person(self, booking: World) -> None:
    order = await booking.order()
    debit = await booking.debit("737", end_to_end_id=order.end_to_end_id)
    assert (await booking.settle(order, debit, "end_to_end_id"))["reason"] == "amount_mismatch"
    await booking.nothing_booked()

  async def test_refuses_an_invoice_that_is_no_longer_open_for_the_orders_amount(self, booking: World) -> None:
    order, debit = await booking.order(), await booking.debit()
    for status, paid, remaining in (("paid", 737.5, 0), ("partially_paid", 400, 337.5)):
      await booking.set_invoice(status=status, paid_amount=paid, remaining_amount=remaining)
      assert (await booking.settle(order, debit))["reason"] == "invoice_not_matchable"
    await booking.nothing_booked()

  async def test_falls_back_when_there_is_no_open_period_for_the_debit_date(self, ledger: World) -> None:
    order, debit = await ledger.order(), await ledger.debit(day=date(2027, 1, 4))
    assert await ledger.settle(order, debit) == {
      "ok": False,
      "reason": "booking_failed",
      "code": "INVOICE_PAID_NO_FISCAL_PERIOD",
      "details": {"paymentDate": "2027-01-04"},
    }
    await ledger.nothing_booked()

  async def test_falls_back_when_the_engine_refuses_a_locked_period_with_its_code(self, ledger: World, monkeypatch: pytest.MonkeyPatch) -> None:
    order, debit = await ledger.order(), await ledger.debit()

    async def refuses(*_: Any, **__: Any) -> None:
      raise TargetPeriodLockedError("2026-03-16", "2026-03-31")

    monkeypatch.setattr(engine, "create_journal_entry", refuses)
    settled = await ledger.settle(order, debit)
    assert (settled["reason"], settled["code"]) == ("booking_failed", "TARGET_PERIOD_LOCKED")
    await ledger.nothing_booked()


class TestABlockOnWhatTheSettlementBooks:
  """A block (Spärr), accounted#145: the settlement of an unbooked invoice books the purchase itself."""

  @pytest.mark.parametrize("criteria", [{"counterparty_key": "derome bygg"}, {"accounts": ["6540"]}])
  async def test_leaves_an_unbooked_invoice_a_block_may_hold_to_a_person(self, booking: World, criteria: dict[str, Any]) -> None:
    await insert_rule(booking.session, booking.company, booking.user.id, **criteria)
    await booking.set_invoice(registration_journal_entry_id=None)
    async with replica(booking.session):
      await booking.session.execute(
        text("INSERT INTO supplier_invoice_items (supplier_invoice_id, description, line_total, account_number) VALUES (:i, 'Konsulttjänst', 590, '6540')"),
        {"i": booking.invoice.invoice_id},
      )
    assert (await booking.settle(await booking.order(), await booking.debit()))["reason"] == "booking_review_rule"
    await booking.nothing_booked()

  async def test_settles_as_before_when_the_invoice_is_booked_already(self, booking: World) -> None:
    await insert_rule(booking.session, booking.company, booking.user.id, counterparty_key="derome bygg")
    assert (await booking.settle(await booking.order(), await booking.debit()))["ok"] is True

  async def test_settles_as_before_when_no_block_names_it(self, booking: World) -> None:
    await insert_rule(booking.session, booking.company, booking.user.id, accounts=["5410"])
    await booking.set_invoice(registration_journal_entry_id=None)
    assert (await booking.settle(await booking.order(), await booking.debit()))["ok"] is True


class TestADeferringCompanyWhoseInvoiceIsNotBookedYet:
  async def test_books_the_registration_first_as_the_user_who_approved_the_order_then_the_2440_clearing(
    self, ledger: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    lines = [("6540", 590, 0), ("2641", 147.5, 0), ("2440", 0, 737.5)]
    entry_lines = [{"account_number": a, "debit_amount": d, "credit_amount": c, "line_description": None} for a, d, c in lines]
    plan = {
      "ok": True,
      "required": True,
      "supplierInvoiceId": str(ledger.invoice.invoice_id),
      "entry": {
        "entry_date": "2026-03-01",
        "description": "Leverantörsfaktura",
        "lines": entry_lines,
        "total_debit": 737.5,
        "total_credit": 737.5,
        "balanced": True,
        "note": "",
      },
      "payableSek": Decimal("737.5"),
      "createsAccrualSchedules": False,
    }
    registration = await ledger.session.scalar(
      text("SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = :i"), {"i": ledger.invoice.invoice_id}
    )
    posted = text("SELECT count(*) FROM journal_entries WHERE company_id = :c AND entry_date = :d")
    asked: list[Any] = []

    async def plans(ctx: Any, invoice: Any, *, settlement_date: Any) -> dict[str, Any]:
      asked.append((ctx.company_id, ctx.user_id, invoice["id"], settlement_date))
      return plan

    async def books(_ctx: Any, handed: Any) -> dict[str, Any]:
      assert handed is plan
      assert await ledger.session.scalar(posted, {"c": ledger.company, "d": DAY}) == 0  # before the clearing
      return {"ok": True, "journalEntryId": str(registration), "bookedHere": True, "warnings": []}

    monkeypatch.setattr(registration_first, "plan_registration_before_settlement", plans)
    monkeypatch.setattr(registration_first, "book_registration_before_settlement", books)
    settled = await ledger.settle(await ledger.order(), await ledger.debit())
    assert settled["ok"], (settled, ledger.log.lines)
    [(company_id, user_id, invoice_id, settlement_date)] = asked
    assert (str(company_id), str(user_id), invoice_id) == (str(ledger.company), str(ledger.user.id), str(ledger.invoice.invoice_id))
    assert settlement_date == "2026-03-16"
    assert await ledger.session.scalar(posted, {"c": ledger.company, "d": DAY}) == 1

  async def test_a_refused_registration_leaves_the_order_for_a_person_with_the_bokfor_code_nothing_written(
    self, ledger: World, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    details = {"invoice_date": "2026-02-28", "registration_first": True}

    async def refuses(*_: Any, **_kw: Any) -> dict[str, Any]:
      return {"ok": False, "code": "PERIOD_LOCKED", "details": details}

    monkeypatch.setattr(registration_first, "plan_registration_before_settlement", refuses)
    order = await ledger.order()
    assert await ledger.settle(order, await ledger.debit()) == {"ok": False, "reason": "booking_failed", "code": "PERIOD_LOCKED", "details": details}
    await ledger.nothing_booked()
    assert (await read_order(ledger.session, order.id))["status"] == "accepted"


class TestTheDebitOfAnOrderInABankIngest:
  """The bank still answered ACSP when the debit came in, and the debit names neither the order nor the payee, so the trigger's rule does
  not reach the order and the pass links it."""

  UNLINKED = "debit-settled payment order could not be linked to its payment row"

  async def debit(self, world: World, **columns: Any) -> UUID:
    return await world.debit(day=date(2026, 10, 20), description="BETALNING", **columns)

  def errors(self, world: World) -> list[tuple[Any, ...]]:
    return [(line["msg"], line["orderId"], line["code"]) for line in world.log.lines if line["level"] == "error"]

  async def test_books_the_debit_and_links_the_order_with_its_event(self, booking: World) -> None:
    order, debit = await booking.order(), await self.debit(booking)
    outcome, batch = await booking.ingest(debit)
    assert (outcome, batch.result["auto_matched_invoices"]) == ("explained", 1)
    [args] = booking.booked
    assert args["match"]["newState"]["matched_by"] == "amount_account_date"
    row = await read_order(booking.session, order.id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    [event] = await booking.matched(order.id)
    assert (event["from_status"], event["to_status"]) == ("accepted", "executed")
    assert self.errors(booking) == []

  async def test_logs_a_refused_link_with_the_order_id_the_booking_stands_and_the_order_waits_for_a_person(self, booking: World) -> None:
    order, debit = await booking.order(), await self.debit(booking)
    async with refuse(booking.session, "payment_orders", message="canceling statement due to statement timeout", errcode="57014"):
      outcome, _ = await booking.ingest(debit)
    assert (outcome, len(booking.booked)) == ("explained", 1)
    assert await booking.matched(order.id) == []
    assert self.errors(booking) == [(self.UNLINKED, str(order.id), "57014")]

  async def test_logs_an_order_that_moved_between_the_read_and_the_link_with_its_id(self, booking: World) -> None:
    order, debit = await booking.order(), await self.debit(booking)
    async with lost_update(booking.session, "payment_orders"):
      settled = await booking.settle(order, debit, "amount_account_date")
    assert (settled["ok"], settled["orderLinked"], settled["linkedBy"]) == (True, False, None)
    assert await booking.matched(order.id) == []
    assert self.errors(booking) == [(self.UNLINKED, str(order.id), None)]

  async def test_never_links_from_a_bank_file_the_person_uploaded_the_booking_is_as_before(self, booking: World) -> None:
    order, debit = await booking.order(), await self.debit(booking, import_source="camt053")
    await booking.act_as("user")
    outcome, _ = await booking.ingest(debit)
    assert (outcome, len(booking.booked)) == ("explained", 1)
    assert (await read_order(booking.session, order.id))["status"] == "accepted"
    assert await booking.matched(order.id) == []
    assert self.errors(booking) == [(self.UNLINKED, str(order.id), "42501")]

  async def test_links_from_a_poll_a_person_starts(self, booking: World) -> None:
    order, debit = await booking.order(), await self.debit(booking)
    await booking.act_as("user")
    await booking.ingest(debit)
    assert (await read_order(booking.session, order.id))["status"] == "executed"
    assert len(await booking.matched(order.id)) == 1

  @pytest.mark.parametrize("import_source", ["camt053", None])
  @pytest.mark.parametrize("caller", SERVICE_CALLERS)
  async def test_links_a_debit_outside_the_feeds_when_a_service_caller_ingests_it(self, booking: World, caller: ActorType, import_source: str | None) -> None:
    order, debit = await booking.order(), await self.debit(booking, import_source=import_source)
    await booking.act_as(caller)
    outcome, _ = await booking.ingest(debit)
    assert (outcome, len(booking.booked)) == ("explained", 1)
    row = await read_order(booking.session, order.id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    assert row["supplier_invoice_payment_id"] is not None
    [event] = await booking.matched(order.id)
    assert (event["from_status"], event["to_status"], event["detail"]["by"]) == ("accepted", "executed", "debit")
    assert self.errors(booking) == []

  async def test_settles_an_order_awaiting_its_second_signer_with_an_api_keys_debit(self, booking: World) -> None:
    order, debit = await booking.order("awaiting_second_signer"), await self.debit(booking, import_source="mcp")
    await booking.act_as("api_key")
    settled = await booking.settle(order, debit, "amount_account_date")
    assert (settled["ok"], settled["orderLinked"], settled["linkedBy"]) == (True, True, "debit")
    assert (await read_order(booking.session, order.id))["status"] == "executed"
    [event] = await booking.matched(order.id)
    assert event["from_status"] == "awaiting_second_signer"


class TestLoadOpenPaymentOrders:
  async def test_loads_the_signed_unmatched_orders_within_the_lookback(self, booking: World) -> None:
    order = await booking.order("accepted")
    assert [o["id"] for o in await load_open_payment_orders(booking.session, booking.company)] == [str(order.id)]
    assert await load_open_payment_orders(booking.session, uuid4()) == []
    assert await load_open_payment_orders(booking.session, booking.company, datetime.now(UTC) + timedelta(days=61)) == []
    await booking.settle(order, await booking.debit())
    assert await load_open_payment_orders(booking.session, booking.company) == []

  async def test_an_unsent_order_is_not_loaded_and_a_failed_read_is_an_empty_list(self, world: World) -> None:
    await world.order("approved")
    assert await load_open_payment_orders(world.session, world.company) == []
    async with failing_statement(world.session, "FROM payment_orders"):
      assert await load_open_payment_orders(world.session, world.company) == []

  async def test_loads_the_rcvd_order_of_a_finished_signing_as_signed_and_drops_one_whose_signing_is_open(self, world: World) -> None:
    signed = await world.tax_order()
    await world.tax_order(signed=False, day=NEXT_DAY)
    [order] = await load_open_payment_orders(world.session, world.company)
    assert order["id"] == str(signed)
    assert order["signed_at"].startswith("2026-03-15T17:09:00")


class TestLinkOrderToDebit:
  TEXT = "5050-1055 Betalning"

  async def test_moves_the_order_of_a_finished_signing_to_executed_on_its_debits_day_and_books_nothing(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    assert await world.link(order_id, debit) == {"ok": True, "fromStatus": "awaiting_signature"}
    row = await read_order(world.session, order_id)
    assert (row["status"], row["matched_transaction_id"], row["supplier_invoice_payment_id"]) == ("executed", debit, None)
    assert row["executed_at"] == datetime(2026, 3, 16, tzinfo=UTC)
    [event] = await world.matched(order_id)
    assert event["detail"] == {
      "transaction_id": str(debit),
      "by": "debit",
      "method": "payment_order",
      "matched_by": "payee",
      "purpose": "skattekonto",
      "debit_date": "2026-03-16",
    }
    # Linked once: neither the order nor the debit is taken again.
    assert (await world.link(order_id, debit))["reason"] == "order_not_linkable"
    assert (await world.link(await world.tax_order(day=NEXT_DAY), debit))["reason"] == "transaction_linked_elsewhere"

  async def test_leaves_an_unfinished_signing_and_a_debit_of_another_amount(self, world: World) -> None:
    debit = await world.debit("12345", description=self.TEXT)
    assert (await world.link(await world.tax_order(signed=False, day=NEXT_DAY), debit))["reason"] == "order_not_linkable"
    order_id = await world.tax_order()
    assert (await world.link(order_id, await world.debit("12344", description=self.TEXT)))["reason"] == "debit_does_not_match"
    assert (await read_order(world.session, order_id))["status"] == "awaiting_signature"

  async def test_a_refused_link_is_an_error_with_the_order_id(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    async with refuse(world.session, "payment_orders", message="no link"):
      assert await world.link(order_id, debit) == {"ok": False, "reason": "link_failed"}
    [line] = world.log.lines
    assert (line["level"], line["orderId"], line["error"]) == ("error", str(order_id), "no link")
    assert await world.matched(order_id) == []

  async def test_keeps_the_time_the_bank_reported_for_an_order_it_already_executed(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    reported = datetime(2026, 3, 16, 3, tzinfo=UTC)
    await world.session.execute(text("UPDATE payment_orders SET status = 'executed', executed_at = :at WHERE id = :o"), {"at": reported, "o": order_id})
    assert await world.link(order_id, debit) == {"ok": True, "fromStatus": "executed"}
    assert (await read_order(world.session, order_id))["executed_at"] == reported

  async def test_reports_a_lost_compare_and_set_without_an_event(self, world: World) -> None:
    order_id, debit = await world.tax_order(), await world.debit("12345", description=self.TEXT)
    async with lost_update(world.session, "payment_orders"):
      assert await world.link(order_id, debit) == {"ok": False, "reason": "link_failed"}
    assert [line["level"] for line in world.log.lines] == ["warn"]
    assert await world.matched(order_id) == []


class TestTheIngestPassAndADebitOfAnOrderWithoutAnInvoice:
  TEXT = "5050-1055 Betalning"
  UNLINKED = "payment order could not be linked to its debit"

  def logged(self, world: World) -> list[tuple[Any, ...]]:
    return [(line["level"], line["msg"], line["orderId"], line.get("code") or line.get("reason")) for line in world.log.lines]

  async def test_links_the_order_and_leaves_the_row_to_the_passes_after_it_nothing_booked_no_hint(self, booking: World) -> None:
    order_id, debit = await booking.tax_order(), await booking.debit("12345", description=self.TEXT)
    outcome, batch = await booking.ingest(debit)
    assert (outcome, batch.claims.has("payment_order", order_id), batch.result["auto_matched_invoices"]) == ("none", True, 0)
    row = await read_order(booking.session, order_id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    assert len(await booking.matched(order_id)) == 1
    cast(AsyncMock, batch.log_match).assert_not_called()
    cast(AsyncMock, batch.update_transaction).assert_not_called()
    await booking.nothing_booked()

  async def test_logs_a_refused_link_with_the_order_id_and_leaves_the_order_to_the_status_sync(self, booking: World) -> None:
    order_id, debit = await booking.tax_order(), await booking.debit("12345", description=self.TEXT)
    async with refuse(booking.session, "payment_orders", message="canceling statement due to statement timeout", errcode="57014"):
      outcome, _ = await booking.ingest(debit)
    assert outcome == "none"
    assert await booking.matched(order_id) == []
    assert self.logged(booking) == [
      ("error", self.UNLINKED, str(order_id), "57014"),
      ("info", "payment order left for the status sync", str(order_id), "link_failed"),
    ]

  async def test_never_links_from_a_bank_file_the_person_uploaded(self, booking: World) -> None:
    order_id, debit = await booking.tax_order(), await booking.debit("12345", description=self.TEXT, import_source="csv_generic")
    await booking.act_as("user")
    outcome, _ = await booking.ingest(debit)
    assert outcome == "none"
    assert (await read_order(booking.session, order_id))["status"] == "awaiting_signature"
    assert await booking.matched(order_id) == []
    assert self.logged(booking)[0] == ("error", self.UNLINKED, str(order_id), "42501")

  @pytest.mark.parametrize("import_source", ["csv_generic", None])
  @pytest.mark.parametrize("caller", SERVICE_CALLERS)
  async def test_links_a_debit_outside_the_feeds_when_a_service_caller_ingests_it(self, booking: World, caller: ActorType, import_source: str | None) -> None:
    order_id, debit = await booking.tax_order(), await booking.debit("12345", description=self.TEXT, import_source=import_source)
    await booking.act_as(caller)
    outcome, _ = await booking.ingest(debit)
    assert outcome == "none"
    row = await read_order(booking.session, order_id)
    assert (row["status"], row["matched_transaction_id"]) == ("executed", debit)
    [event] = await booking.matched(order_id)
    assert (event["from_status"], event["to_status"]) == ("awaiting_signature", "executed")
    assert [line[0] for line in self.logged(booking)] == ["info"]
    await booking.nothing_booked()

  async def test_does_nothing_for_an_order_whose_signing_did_not_finish(self, booking: World) -> None:
    order_id = await booking.tax_order(signed=False)
    outcome, batch = await booking.ingest(await booking.debit("12345", description=self.TEXT))
    assert (outcome, batch.claims.has("payment_order", order_id)) == ("none", False)
    assert (await read_order(booking.session, order_id))["status"] == "awaiting_signature"


class TestAnExecutedSkattekontoPaymentAndItsBankDebit:
  """Its debit is booked once, like any bank row to Skatteverket: the order never creates a journal entry."""

  async def executed(self, world: World) -> tuple[dict[str, Any], UUID]:
    order_id = await world.tax_order()
    await world.session.execute(text("UPDATE payment_orders SET status = 'executed', executed_at = now() WHERE id = :o"), {"o": order_id})
    [order] = await load_open_payment_orders(world.session, world.company)
    return order, await world.debit("12345", description="SKATTEVERKET BG 50501055", end_to_end_id=order["end_to_end_id"])

  async def test_is_no_order_a_debit_settles_even_when_the_debit_names_its_end_to_end_id(self, world: World) -> None:
    order, debit = await self.executed(world)
    row = pg_row((await world.session.execute(text("SELECT * FROM transactions WHERE id = :t"), {"t": debit})).mappings().one())
    assert find_order_for_debit(debit_of_transaction(row), [order]) is None

  async def test_is_loaded_with_the_open_orders_only_as_one_its_debit_links(self, world: World) -> None:
    order, _ = await self.executed(world)
    assert (is_debit_linkable_order(order), is_debit_settleable_order(order)) == (True, False)

  async def test_is_refused_by_the_settlement_before_anything_is_booked(self, booking: World) -> None:
    order, debit = await self.executed(booking)
    settled = await booking.settle(CreatedOrder(UUID(order["id"]), order["end_to_end_id"]), debit, "end_to_end_id")
    assert (settled["ok"], settled["reason"]) == (False, "order_not_open")
    await booking.nothing_booked()
