"""Port of src/lib/invoices/__tests__/credit-invoice.test.ts (24 cases): creditInvoice, the credit every door runs.

The TS answered from queued rows and read what creditInvoice wrote; here the original, its verifikat and the period are
database rows, the reversal posts through the real engine and the cases read what stands. A verifikat the engine refuses,
a concurrent credit and a link that finds nothing are injected where the TS's mock stood for them. Today is 2026-10-13."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping import engine
from api.invoices import credit_invoice as credit_module
from api.invoices import issue_credit_note
from api.invoices.build_credit_note import build_credit_note_fields, build_credit_note_item
from api.invoices.credit_invoice import CreditInvoiceResult, CreditRefusal, credit_invoice, credit_note_refusal
from api.models.user import User
from api.tests.banking.conftest import replica
from api.tests.bookkeeping.engine_fakes import insert_accounts
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry
from api.tests.invoicing.conftest import RenderSpy, insert_customer, insert_invoice, insert_items, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TODAY = "2026-10-13"
UNDONE_AT = datetime(2026, 11, 27, 10, tzinfo=UTC)

# 10 000 kr arbete + 25 % moms = 12 500; ROT 30 % of the labour incl. moms is 3 750, Skatteverket's share (1513); the
# customer owes 8 750 (1510).
ROT_ITEM: dict[str, Any] = {
  "description": "Arbete",
  "quantity": 10,
  "unit": "tim",
  "unit_price": 1000,
  "line_total": 10000,
  "vat_rate": 25,
  "vat_amount": 2500,
  "revenue_account": "3041",
  "deduction_type": "rot",
  "deduction_amount": 3750,
  "labor_hours": 10,
  "work_type": "bygg",
}
PLAIN_ITEM = {**ROT_ITEM, "revenue_account": None, "deduction_type": None, "deduction_amount": 0, "labor_hours": None, "work_type": None}


class TestCreditNoteRefusal:
  def test_refuses_a_credit_note_crediting_it_would_reverse_the_same_sale_twice(self) -> None:
    original = {"status": "sent", "total": -1250, "document_type": "invoice", "credited_invoice_id": "x", "invoice_number": "KR-1"}
    assert credit_note_refusal(original) == CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"reason": "credit_note"})

  @pytest.mark.parametrize("status", ["paid", "sent", "overdue", "credited"])
  def test_refuses_a_credit_note_imported_without_a_link_to_its_original(self, status: str) -> None:
    original = {"status": status, "total": -9556, "document_type": "invoice", "credited_invoice_id": None, "invoice_number": "344"}
    assert credit_note_refusal(original) == CreditRefusal("INVOICE_CREDIT_NOT_INVOICE", {"reason": "credit_note"})

  @pytest.mark.parametrize(
    ("original", "code"),
    [
      ({"status": "sent", "document_type": "proforma", "invoice_number": "P-1"}, "INVOICE_CREDIT_NOT_INVOICE"),
      ({"status": "credited", "invoice_number": "F-1"}, "INVOICE_CREDIT_ALREADY_CREDITED"),
      ({"status": "draft", "invoice_number": None}, "INVOICE_CREDIT_NOT_SENT"),
      ({"status": "partially_paid", "invoice_number": "F-1"}, "INVOICE_CREDIT_NOT_SENT"),
      ({"status": "sent", "invoice_number": "F-1", "deduction_reclaimed_total": 100}, "INVOICE_CREDIT_ROT_RUT_RECLAIMED"),
      ({"status": "sent", "invoice_number": None, "external_invoice_number": None}, "INVOICE_CREDIT_NO_NUMBER"),
    ],
  )
  def test_refuses_with_its_code(self, original: dict[str, Any], code: str) -> None:
    refusal = credit_note_refusal(original)
    assert refusal is not None
    assert refusal.code == code

  def test_takes_a_sent_paid_or_overdue_invoice(self) -> None:
    for status in ("sent", "paid", "overdue"):
      assert credit_note_refusal({"status": status, "total": 1250, "invoice_number": "F-1"}) is None
    # A zero total is not a credit note.
    assert credit_note_refusal({"status": "sent", "total": 0, "invoice_number": "F-1"}) is None


class World:
  """A faktureringsmetod aktiebolag with an open 2026 and its invoice F-1042, sent and booked unless said otherwise."""

  def __init__(self, session: AsyncSession, company: UUID, user: User, period: UUID) -> None:
    self.session, self.company, self.user, self.period = session, company, user, period
    self.original: UUID
    self.seeded_entry: UUID | None = None
    self.cancelled_schedules: list[Any] = []

  async def seed(self, items: list[dict[str, Any]] | None = None, *, booked: bool = True, **columns: Any) -> None:
    values: dict[str, Any] = {
      "invoice_number": "F-1042",
      "status": "sent",
      "invoice_date": date(2026, 9, 1),
      "due_date": date(2026, 10, 1),
      "subtotal_sek": 10000,
      "vat_amount_sek": 2500,
      "total_sek": 12500,
      "moms_ruta": "05",
      "deduction_total": 3750 if items is None else 0,
      **columns,
    }
    if booked:
      values["journal_entry_id"] = self.seeded_entry = await insert_posted_journal_entry(
        self.session,
        Seeded(self.user.id, self.company, self.period),
        voucher_number=1,
        entry_date=date(2026, 9, 1),
        source_type="invoice_created",
        lines=(Line("1510", debit_amount=Decimal(12500)), Line("3001", credit_amount=Decimal(10000)), Line("2611", credit_amount=Decimal(2500))),
      )
      await self.session.execute(text("UPDATE voucher_sequences SET last_number = 1 WHERE company_id = :c"), {"c": self.company})
    customer = await insert_customer(self.session, self.company, self.user.id, "Kund")
    self.original = await insert_invoice(self.session, self.company, self.user.id, customer_id=customer, **values)
    await insert_items(self.session, self.original, [ROT_ITEM] if items is None else items)

  async def seed_credit_note(self, **columns: Any) -> UUID:
    """The credit note as create_credit_note_draft writes it."""
    original = await self.row(self.original)
    items = (await self.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = :i"), {"i": self.original})).mappings().all()
    reference = original["invoice_number"]
    fields = build_credit_note_fields(original, original_reference=reference, reason=None, today=TODAY)
    del fields["default_dimensions"]
    credit_id = await insert_invoice(
      self.session,
      self.company,
      self.user.id,
      **{
        **fields,
        "invoice_number": f"KR-{reference}",
        "invoice_date": date.fromisoformat(TODAY),
        "due_date": date.fromisoformat(TODAY),
        "status": "draft",
        "creation_complete": True,
        **columns,
      },
    )
    rows = [build_credit_note_item(str(credit_id), item) for item in items]
    await insert_items(self.session, credit_id, [{k: v for k, v in row.items() if k not in ("invoice_id", "sort_order", "dimensions")} for row in rows])
    return credit_id

  async def credit(self, **options: Any) -> CreditInvoiceResult:
    return await credit_invoice(
      self.session, company_id=self.company, user_id=self.user.id, log=structlog.get_logger("test"), invoice_id=str(self.original), **options
    )

  async def row(self, invoice_id: UUID | str) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM invoices WHERE id = CAST(:i AS uuid)"), {"i": str(invoice_id)})).mappings().one())

  async def credit_notes(self) -> list[dict[str, Any]]:
    result = await self.session.execute(text("SELECT * FROM invoices WHERE company_id = :c AND id <> :o"), {"c": self.company, "o": self.original})
    return [dict(row) for row in result.mappings()]

  async def items_of(self, invoice_id: UUID | str) -> list[dict[str, Any]]:
    result = await self.session.execute(text("SELECT * FROM invoice_items WHERE invoice_id = CAST(:i AS uuid) ORDER BY sort_order"), {"i": str(invoice_id)})
    return [dict(row) for row in result.mappings()]

  async def entries(self) -> list[dict[str, Any]]:
    """The verifikat the credit posted, in voucher order."""
    result = await self.session.execute(
      text("""
        SELECT * FROM journal_entries WHERE company_id = :c AND id IS DISTINCT FROM CAST(:seeded AS uuid) ORDER BY voucher_number
      """),
      {"c": self.company, "seeded": str(self.seeded_entry) if self.seeded_entry else None},
    )
    return [dict(row) for row in result.mappings()]

  async def lines(self, entry_id: Any) -> dict[str, tuple[Decimal, Decimal]]:
    result = await self.session.execute(
      text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:e AS uuid)"), {"e": str(entry_id)}
    )
    return {account: (debit, credit) for account, debit, credit in result}

  async def assert_nothing_written(self, credit_notes: int = 0) -> None:
    assert len(await self.credit_notes()) == credit_notes
    assert await self.entries() == []


@pytest_asyncio.fixture
async def w(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User, render_spy: RenderSpy) -> World:
  render_spy.buffer = b"%PDF-1.4\n%fake-pdf\n"
  monkeypatch.setattr(credit_module, "today_iso_stockholm", lambda: TODAY)
  await upsert_settings(session, company, user.id, company_name="Test AB", accounting_method="accrual", entity_type="aktiebolag")
  await insert_accounts(session, company, user.id, "1510", "1513", "2611", "2970", "3001", "3041")
  world = World(session, company, user, await insert_fiscal_period(session, user.id, company))
  cancel = issue_credit_note.cancel_schedules_for_source

  async def cancel_schedules(*args: Any, **kwargs: Any) -> Any:
    world.cancelled_schedules.append(kwargs)
    return await cancel(*args, **kwargs)

  monkeypatch.setattr(issue_credit_note, "cancel_schedules_for_source", cancel_schedules)
  return world


@pytest.fixture
def refuse_credit_entry(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
  """The engine refuses the reversing verifikat, and only that one."""
  create = engine.create_journal_entry

  def install() -> None:
    async def refusing(session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
      if input_["source_type"] == "credit_note":
        raise RuntimeError("Period locked")
      return await create(session, company_id, user_id, input_, *args, **kwargs)

    monkeypatch.setattr(engine, "create_journal_entry", refusing)

  return install


@pytest.mark.asyncio
class TestCreditInvoice:
  async def test_mirrors_a_rot_invoice_1513_for_skatteverket_1510_for_the_customer_the_override_account_debited(self, w: World) -> None:
    await w.seed()
    result = await w.credit(reason="Fel pris")
    assert result.ok, result
    [credit] = await w.credit_notes()
    assert (result.credit_note_id, result.journal_entry_id) == (str(credit["id"]), str(credit["journal_entry_id"]))
    assert (credit["status"], credit["notes"], credit["invoice_number"]) == ("sent", "Fel pris", "KR-F-1042")
    # The credit items carry everything the reversal books from.
    [item] = await w.items_of(credit["id"])
    assert {k: item[k] for k in ("quantity", "line_total", "revenue_account", "deduction_type", "deduction_amount", "work_type")} == {
      "quantity": -10,
      "line_total": -10000,
      "revenue_account": "3041",
      "deduction_type": "rot",
      "deduction_amount": 3750,
      "work_type": "bygg",
    }
    [entry] = await w.entries()
    assert (entry["source_type"], entry["status"], entry["entry_date"]) == ("credit_note", "posted", date.fromisoformat(TODAY))
    assert await w.lines(entry["id"]) == {"3041": (10000, 0), "2611": (2500, 0), "1513": (0, 3750), "1510": (0, 8750)}
    original = await w.row(w.original)
    assert (original["status"], original["remaining_amount"]) == ("credited", 0)
    # The schedules of a periodised original stop (faktureringsmetoden).
    assert w.cancelled_schedules == [{"invoice_id": str(w.original), "reversal_date": TODAY}]
    # The issued credit note is archived as underlag on its verifikat, and no delivery is recorded.
    documents = await w.session.execute(text("SELECT mime_type, journal_entry_id FROM document_attachments WHERE company_id = :c"), {"c": w.company})
    assert [tuple(row) for row in documents] == [("application/pdf", entry["id"])]
    assert (await w.session.execute(text("SELECT count(*) FROM invoice_deliveries WHERE invoice_id = :i"), {"i": credit["id"]})).scalar_one() == 0

  async def test_reverses_a_deferred_line_on_its_29xx_account(self, w: World) -> None:
    await w.seed([{**PLAIN_ITEM, "accrual_period_start": date(2026, 9, 1), "accrual_period_end": date(2027, 2, 28), "accrual_balance_account": "2970"}])
    result = await w.credit()
    assert result.ok, result
    lines = await w.lines(result.journal_entry_id)
    assert lines["2970"][0] == 10000
    assert not any(account.startswith("30") for account in lines)

  async def test_turns_a_rabatt_row_around_it_comes_back_positive_and_the_verifikat_reverses_what_the_original_booked(self, w: World) -> None:
    # 1 000 kr and a -100 kr rabatt at 25 %: the original booked 900 revenue and 225 moms on a 1 125 kr receivable.
    row = {**PLAIN_ITEM, "quantity": 1}
    await w.seed(
      [{**row, "unit_price": 1000, "line_total": 1000, "vat_amount": 250}, {**row, "unit_price": -100, "line_total": -100, "vat_amount": -25}],
      subtotal=900,
      subtotal_sek=900,
      vat_amount=225,
      vat_amount_sek=225,
      total=1125,
      total_sek=1125,
    )
    result = await w.credit()
    assert result.ok, result
    [credit] = await w.credit_notes()
    # The kreditfaktura's rows add up to its own header (-900 / -225).
    assert (credit["subtotal"], credit["vat_amount"], credit["total"]) == (-900, -225, -1125)
    assert [(i["quantity"], i["unit_price"], i["line_total"], i["vat_amount"]) for i in await w.items_of(credit["id"])] == [
      (-1, 1000, -1000, -250),
      (-1, -100, 100, 25),
    ]
    assert await w.lines(result.journal_entry_id) == {"3001": (900, 0), "2611": (225, 0), "1510": (0, 1125)}

  async def test_numbers_a_self_billed_original_kr_its_external_number(self, w: World) -> None:
    await w.seed(invoice_number=None, external_invoice_number="SB-77", is_self_billed=True)
    assert (await w.credit()).ok
    [credit] = await w.credit_notes()
    assert (credit["invoice_number"], credit["credited_invoice_id"]) == ("KR-SB-77", w.original)

  async def test_refuses_a_credit_note_as_the_original_before_anything_is_written(self, w: World) -> None:
    await w.seed()
    invoice = w.original
    w.original = await w.seed_credit_note(status="sent")
    result = await w.credit()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_NOT_INVOICE")
    assert [row["id"] for row in await w.credit_notes()] == [invoice]
    assert await w.entries() == []

  async def test_refuses_an_imported_credit_note_with_no_link_to_its_original_before_anything_is_written(self, w: World) -> None:
    await w.seed(
      [PLAIN_ITEM],
      booked=False,
      status="paid",
      invoice_number="344",
      subtotal=-10000,
      subtotal_sek=-10000,
      vat_amount=-2500,
      vat_amount_sek=-2500,
      total=-12500,
      total_sek=-12500,
    )
    result = await w.credit()
    assert (result.ok, result.code, result.details) == (False, "INVOICE_CREDIT_NOT_INVOICE", {"reason": "credit_note"})
    await w.assert_nothing_written()

  @pytest.mark.parametrize("reason", ["period_locked_at_set", "period_is_closed", "no_fiscal_period"])
  async def test_refuses_before_any_write_when_today_cannot_take_the_verifikat(self, w: World, reason: str) -> None:
    await w.seed()
    change = {
      "period_locked_at_set": "locked_at = now()",
      "period_is_closed": "is_closed = true, closed_at = now(), locked_at = now()",
      "no_fiscal_period": "period_end = '2026-09-30'",
    }[reason]
    async with replica(w.session):
      await w.session.execute(text(f"UPDATE fiscal_periods SET {change} WHERE id = :p"), {"p": w.period})
    result = await w.credit()
    period = {} if reason == "no_fiscal_period" else {"fiscal_period_id": str(w.period)}
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_PERIOD_LOCKED")
    assert result.details == {"reason": reason, **period, "invoice_date": TODAY}
    await w.assert_nothing_written()

  async def test_keeps_the_draft_and_leaves_the_original_untouched_when_the_verifikat_is_refused(
    self, w: World, refuse_credit_entry: Callable[[], None]
  ) -> None:
    await w.seed()
    refuse_credit_entry()
    result = await w.credit()
    assert (result.ok, result.code, result.details) == (False, "INVOICE_CREDIT_ISSUE_INCOMPLETE", {"failure_steps": ["journal_entry"]})
    assert result.posted_ids is None
    [credit] = await w.credit_notes()
    assert (credit["status"], credit["journal_entry_id"]) == ("draft", None)
    assert (await w.row(w.original))["status"] == "sent"

  async def test_reuses_the_kept_draft_on_a_retry_instead_of_creating_a_second_credit_note(self, w: World) -> None:
    await w.seed()
    draft = await w.seed_credit_note()
    result = await w.credit()
    assert (result.ok, result.credit_note_id) == (True, str(draft)), result
    [credit] = await w.credit_notes()
    assert credit["status"] == "sent"

  async def test_refuses_to_credit_again_after_an_undo_the_undone_credit_note_keeps_its_number_and_is_never_reopened(self, w: World) -> None:
    # Kontantmetoden, unpaid: the undone credit note has no verifikat, the shape a cancelled draft is reopened from.
    await upsert_settings(w.session, w.company, w.user.id, accounting_method="cash")
    await w.seed(booked=False)
    async with replica(w.session):
      undone = await w.seed_credit_note(status="cancelled", credit_undone_at=UNDONE_AT)
    before = await w.row(undone)
    result = await w.credit()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_UNDONE_BEFORE")
    assert await w.credit_notes() == [before]
    assert (await w.row(w.original))["status"] == "sent"

  async def test_refuses_when_a_concurrent_credit_won_the_number_and_that_credit_note_was_undone_since(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.seed()
    execute = w.session.execute
    undone: list[UUID] = []

    async def raced(statement: Any, *args: Any, **kwargs: Any) -> Any:
      """The other request's note lands after the draft step looked for one and before its own insert."""
      result = await execute(statement, *args, **kwargs)
      if not undone and "WHERE i.credited_invoice_id" in str(statement):
        monkeypatch.setattr(w.session, "execute", execute)
        async with replica(w.session):
          undone.append(await w.seed_credit_note(status="cancelled", credit_undone_at=UNDONE_AT))
      return result

    monkeypatch.setattr(w.session, "execute", raced)
    result = await w.credit()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_UNDONE_BEFORE")
    assert [(row["id"], row["status"]) for row in await w.credit_notes()] == [(undone[0], "cancelled")]
    assert (await w.row(w.original))["status"] == "sent"

  async def test_reports_a_verifikat_that_posted_before_a_later_step_failed_with_its_ids(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.seed()
    create = engine.create_journal_entry

    async def then_unlinkable(*args: Any, **kwargs: Any) -> Any:
      entry = await create(*args, **kwargs)
      # The compare-and-set on status 'sent' that links the verifikat matches nothing.
      async with replica(w.session):
        await w.session.execute(text("UPDATE invoices SET status = 'draft' WHERE credited_invoice_id = :o"), {"o": w.original})
      return entry

    monkeypatch.setattr(engine, "create_journal_entry", then_unlinkable)
    result = await w.credit()
    [entry] = await w.entries()
    [credit] = await w.credit_notes()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_REPAIR_REQUIRED")
    assert result.posted_ids == {"credit_note_id": str(credit["id"]), "original_invoice_id": str(w.original), "journal_entry_id": str(entry["id"])}

  async def test_credits_an_unpaid_kontantmetod_invoice_without_a_verifikat_and_without_a_period_check(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, accounting_method="cash")
    await w.seed(booked=False)
    async with replica(w.session):
      await w.session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now(), locked_at = now() WHERE id = :p"), {"p": w.period})
    result = await w.credit()
    assert (result.ok, result.journal_entry_id) == (True, None), result
    assert await w.entries() == []
    assert (await w.row(w.original))["status"] == "credited"

  async def test_dry_run_the_would_be_credit_note_nothing_written_no_personnummer_ciphertext(self, w: World) -> None:
    await w.seed(deduction_personnummer_encrypted="cipher", deduction_personnummer_last4="1234")
    result = await w.credit(dry_run=True)
    assert result.ok
    assert result.dry_run
    preview = result.preview
    assert preview is not None
    assert (preview["invoice_number"], preview["total"], preview["deduction_total"]) == ("KR-F-1042", -12500, 3750)
    assert preview["would_create_journal_entry"] is True
    [item] = preview["items"]
    assert (item["deduction_type"], item["revenue_account"]) == ("rot", "3041")
    assert "invoice_id" not in item
    assert "deduction_personnummer_encrypted" not in preview
    assert "would_book_original_first" not in preview
    await w.assert_nothing_written()


@pytest.mark.asyncio
class TestADeferredOriginalThatWasNeverBooked:
  """accounted#45: faktureringsmetoden with defer_invoice_booking sends invoices without a verifikat. Crediting one that was
  never booked books the original first (the Bokför step, its own date) and then the credit, both balanced, in that order; a
  refusal there refuses the credit before anything is written."""

  @pytest_asyncio.fixture(autouse=True)
  async def _deferring(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, defer_invoice_booking=True)

  async def test_books_the_original_on_its_own_date_then_the_mirrored_credit_two_balanced_verifikat_in_that_order(self, w: World) -> None:
    await w.seed([PLAIN_ITEM], booked=False)
    result = await w.credit()
    assert result.ok, result
    original, credit = await w.entries()
    assert (result.original_journal_entry_id, result.journal_entry_id) == (str(original["id"]), str(credit["id"]))
    assert (original["source_type"], original["source_id"], original["entry_date"]) == ("invoice_created", w.original, date(2026, 9, 1))
    assert (credit["source_type"], str(credit["source_id"])) == ("credit_note", result.credit_note_id)
    assert f"avser verifikation {original['voucher_series']}-{original['voucher_number']}" in credit["description"]
    booked, reversed_ = await w.lines(original["id"]), await w.lines(credit["id"])
    assert booked == {"1510": (12500, 0), "3001": (0, 10000), "2611": (0, 2500)}
    # The credit is the exact mirror of the original, account by account.
    assert reversed_ == {account: (credit_amount, debit_amount) for account, (debit_amount, credit_amount) in booked.items()}

  async def test_refuses_before_any_write_when_the_originals_date_is_in_a_closed_period(self, w: World) -> None:
    await w.seed([PLAIN_ITEM], booked=False, invoice_date=date(2025, 9, 1))
    closed = await insert_fiscal_period(
      w.session, w.user.id, w.company, is_closed=True, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    )
    result = await w.credit()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_ORIGINAL_PERIOD_LOCKED")
    assert result.details == {
      "original_invoice_id": str(w.original),
      "reason": "period_is_closed",
      "fiscal_period_id": str(closed),
      "invoice_date": "2025-09-01",
    }
    await w.assert_nothing_written()

  async def test_refuses_before_any_write_when_no_fiscal_year_covers_the_originals_date(self, w: World) -> None:
    await w.seed([PLAIN_ITEM], booked=False, invoice_date=date(2025, 9, 1))
    result = await w.credit()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_ORIGINAL_BOOK_FAILED")
    assert result.details is not None
    assert (result.details["original_invoice_id"], result.details["original_booking_code"]) == (str(w.original), "INVOICE_BOOK_NO_FISCAL_PERIOD")
    await w.assert_nothing_written()

  async def test_dry_run_says_the_original_books_first_and_previews_its_verifikat_writing_nothing(self, w: World) -> None:
    await w.seed([PLAIN_ITEM], booked=False)
    result = await w.credit(dry_run=True)
    assert result.ok
    assert result.dry_run
    preview = result.preview
    assert preview is not None
    assert (preview["would_create_journal_entry"], preview["would_book_original_first"]) == (True, True)
    assert preview["original_journal_entry"]["entry_date"] == "2026-09-01"
    await w.assert_nothing_written()

  async def test_keeps_the_original_booked_and_reports_it_when_the_credit_then_fails_the_draft_back_for_a_retry(
    self, w: World, refuse_credit_entry: Callable[[], None]
  ) -> None:
    await w.seed([PLAIN_ITEM], booked=False)
    refuse_credit_entry()
    result = await w.credit()
    [entry] = await w.entries()
    [credit] = await w.credit_notes()
    assert (result.ok, result.code) == (False, "INVOICE_CREDIT_ISSUE_INCOMPLETE")
    assert result.posted_ids == {
      "credit_note_id": str(credit["id"]),
      "original_invoice_id": str(w.original),
      "original_journal_entry_id": str(entry["id"]),
    }
    original = await w.row(w.original)
    assert (entry["source_type"], original["journal_entry_id"], original["status"]) == ("invoice_created", entry["id"], "sent")
    assert credit["status"] == "draft"

  async def test_books_nothing_first_where_the_company_books_at_issue_the_unlinked_original_is_reversed_as_before(self, w: World) -> None:
    await upsert_settings(w.session, w.company, w.user.id, defer_invoice_booking=False)
    await w.seed([PLAIN_ITEM], booked=False)
    result = await w.credit()
    assert (result.ok, result.original_journal_entry_id) == (True, None), result
    [entry] = await w.entries()
    assert (entry["source_type"], str(entry["id"])) == ("credit_note", result.journal_entry_id)
