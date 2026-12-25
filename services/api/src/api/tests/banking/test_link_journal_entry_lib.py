"""Port of src/lib/transactions/__tests__/link-journal-entry.test.ts (28): has_live_journal_entry_link and
link_transaction_to_journal_entry (api.transactions.link_journal_entry): the junction-row guard, the invoice settlement
side, the room on the verifikat's bank leg and the payment plan.

The TS queued each Supabase answer; here the transaction, verifikat, invoice, junction and payment rows are database rows,
so the settlement side and the carried SEK are read from them. A read error is a lookup the database refuses (an id that
is no uuid), and a refused transactions UPDATE is a BEFORE trigger raising the queued SQLSTATE.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, insert_transaction, refuse, replica
from api.tests.banking.match_fakes import insert_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions import link_journal_entry, link_learning
from api.transactions.link_journal_entry import has_live_journal_entry_link, link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def entry(session: AsyncSession, company: UUID, user: User, *, status: str = "posted", voucher_number: int = 1) -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  je, _ = await insert_entry(session, company, user.id, period, [("1930", 0, 800), ("6110", 800, 0)], status=status, voucher_number=voucher_number)
  return je


async def tx(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """The TS's `base` row: an unbooked -800 SEK outgoing row on 2026-06-11."""
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=-800, tx_date=date(2026, 6, 11), **columns)


async def voucher(session: AsyncSession, company: UUID, user: User, lines: list[Any], *, number: int = 1, on: date = date(2026, 6, 11)) -> UUID:
  period = (
    await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND :d BETWEEN period_start AND period_end"), {"c": company, "d": on})
  ).scalar()
  period = period or await insert_period(session, company, user.id, start=date(on.year, 1, 1), end=date(on.year, 12, 31))
  je, _ = await insert_entry(session, company, user.id, period, lines, entry_date=on, voucher_number=number)
  return je


async def link(session: AsyncSession, company: UUID, user: User, tx_id: UUID, je: UUID, invoice_id: UUID | None = None, *, dry_run: bool = False) -> Any:
  params = {"transactionId": str(tx_id), "journalEntryId": str(je), **({"invoiceId": str(invoice_id)} if invoice_id else {})}
  return await link_transaction_to_journal_entry(session, user.id, company, params, dry_run=dry_run)


async def pointer(session: AsyncSession, tx_id: UUID) -> UUID | None:
  return (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": tx_id})).scalar_one()


async def link_row(session: AsyncSession, company: UUID, user: User, tx_id: UUID, je: UUID, role: str) -> None:
  async with replica(session):
    await session.execute(
      text("""
        INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
        VALUES (:u, :c, :t, :je, -800, :role)
      """),
      {"u": user.id, "c": company, "t": tx_id, "je": je, "role": role},
    )


async def count(session: AsyncSession, table: str) -> int:
  return int((await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one())


class TestHasLiveJournalEntryLink:
  async def test_returns_false_for_a_null_undefined_pointer_without_querying(self, session: AsyncSession, company: UUID) -> None:
    assert await has_live_journal_entry_link(session, company, None) is False
    assert await has_live_journal_entry_link(session, company, "") is False

  async def test_returns_true_when_the_entry_is_posted_a_live_link(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    assert await has_live_journal_entry_link(session, company, je) is True

  async def test_returns_false_when_the_entry_is_reversed_stale_link_988(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": je})
    assert await has_live_journal_entry_link(session, company, je) is False

  async def test_returns_false_when_the_entry_is_cancelled(self, session: AsyncSession, company: UUID, user: User) -> None:
    je = await entry(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'cancelled' WHERE id = :id"), {"id": je})
    assert await has_live_journal_entry_link(session, company, je) is False

  async def test_returns_false_when_the_referenced_entry_row_is_missing(self, session: AsyncSession, company: UUID) -> None:
    assert await has_live_journal_entry_link(session, company, uuid4()) is False

  async def test_fails_closed_returns_true_on_a_read_error_so_a_live_link_is_never_clobbered(self, session: AsyncSession, company: UUID) -> None:
    # The TS's queued `{ error: { message: 'statement timeout' } }`: a lookup the database refuses.
    assert await has_live_journal_entry_link(session, company, "je-1") is True


class TestJunctionRowGuard:
  @pytest.mark.parametrize("code", ["PT409", "XX000"])
  async def test_returns_the_correct_failure_before_any_payment_effects(self, session: AsyncSession, company: UUID, user: User, code: str) -> None:
    t = await tx(session, company, user)
    je = await entry(session, company, user)
    payments, log = await count(session, "invoice_payments"), await count(session, "payment_match_log")
    async with refuse(session, "transactions", "UPDATE", message="bank link rejected", errcode=code):
      outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(je)})
    assert outcome["ok"] is False
    assert outcome["code"] == ("CONFLICT" if code == "PT409" else "LINK_TX_DB_ERROR")
    # The refused link was the only write: no payment row, no match-log row.
    assert (await count(session, "invoice_payments"), await count(session, "payment_match_log")) == (payments, log)
    assert (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": t})).scalar() is None

  async def test_names_a_voucher_that_books_the_bank_ledger_the_wrong_way_before_the_write_with_the_way_through(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    je = await voucher(session, company, user, [("1930", 800, 0), ("3001", 0, 800)])  # in debet only, for a payout of 800
    outcome = await link(session, company, user, t, je)
    assert (outcome["ok"], outcome["code"]) == (False, "BANK_ANCHOR_SETTLEMENT_CHANGED")
    assert "bokför inget uttag (kredit) på 1930" in outcome["details"]["reason"]
    assert await pointer(session, t) is None

  async def test_names_the_guard_refusing_at_the_write_instead_of_a_generic_conflict(self, session: AsyncSession, company: UUID, user: User) -> None:
    t = await tx(session, company, user)
    je = await entry(session, company, user)
    async with refuse(session, "transactions", "UPDATE", message="BANK_ANCHOR_SETTLEMENT_CHANGED", errcode="PT409"):
      outcome = await link(session, company, user, t, je)
    assert (outcome["ok"], outcome["code"]) == (False, "BANK_ANCHOR_SETTLEMENT_CHANGED")
    assert outcome["details"] == {"reason": "BANK_ANCHOR_SETTLEMENT_CHANGED"}

  async def test_refuses_a_transaction_anchored_through_a_bank_line_junction_row_even_though_the_pointer_is_null(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    split_a = await entry(session, company, user, voucher_number=1)
    other = await entry(session, company, user, voucher_number=2)
    await link_row(session, company, user, t, split_a, "bank_line")
    outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(other)})
    assert outcome == {"ok": False, "code": "LINK_TX_TX_ALREADY_LINKED", "details": {"existingJournalEntryId": str(split_a)}}
    # No transactions update ran: the pointer is still NULL.
    assert (await session.execute(text("SELECT journal_entry_id FROM transactions WHERE id = :id"), {"id": t})).scalar() is None

  async def test_lets_a_residual_booking_s_other_row_through_the_row_must_stay_re_linkable_after_a_storno_of_its_main_verifikat(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await tx(session, company, user)
    residual = await entry(session, company, user)
    await link_row(session, company, user, t, residual, "other")
    # The verifikat lookup that follows the guard finds nothing (the TS's queued 'not found').
    outcome = await link_transaction_to_journal_entry(session, user.id, company, {"transactionId": str(t), "journalEntryId": str(uuid4())})
    assert outcome["ok"] is False
    assert outcome["code"] != "LINK_TX_TX_ALREADY_LINKED"
    assert outcome["code"] == "LINK_TX_JE_NOT_FOUND"


REVENUE = [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]
CLEARING = [("1930", 1250, 0), ("1510", 0, 1250)]


class TestTheInvoiceSettlementSide:
  """#3440: a kontantmetod invoice carried over the year end settles on the 151x credit; a revenue-and-moms voucher would
  declare its moms a second time and leave 1510 open. The invoice's own row and the company's method decide the side."""

  async def run(
    self,
    session: AsyncSession,
    company: UUID,
    user: User,
    lines: list[Any],
    *,
    carried: bool = False,
    total: int = 1250,
    notes: tuple[dict[str, Any], ...] = (),
  ) -> Any:
    await session.execute(
      text(
        """
          INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, 'cash')
          ON CONFLICT (company_id) DO UPDATE SET accounting_method = 'cash'
        """
      ),
      {"u": user.id, "c": company},
    )
    carry = await voucher(session, company, user, [("1510", 1250, 0), ("3001", 0, 1250)], number=1, on=date(2026, 12, 31)) if carried else None
    async with replica(session):
      self.tx = await insert_transaction(session, company, user.id, amount=1250, tx_date=date(2027, 2, 15))
      invoice = await insert_invoice(session, company, user.id, total=total, journal_entry_id=carry)
      for i, note in enumerate(notes):
        await insert_invoice(session, company, user.id, total=-500, invoice_number=f"K-{i}", credited_invoice_id=invoice, **note)
    je = await voucher(session, company, user, lines, number=4, on=date(2027, 2, 15))
    return await link(session, company, user, self.tx, je, invoice, dry_run=True)

  async def test_refuses_a_credit_note_imported_without_a_link_as_the_match_doors_do(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await self.run(session, company, user, REVENUE, total=-500)
    assert (outcome["ok"], outcome["code"]) == (False, "LINK_TX_INVOICE_CREDIT_NOTE")

  @pytest.mark.parametrize(
    ("note", "refused"),
    [
      ({"status": "sent", "creation_complete": True}, True),
      ({"status": "cancelled", "creation_complete": True}, False),
      ({"status": "sent", "creation_complete": False}, False),
    ],
    ids=["active", "cancelled", "half-created"],
  )
  async def test_refuses_an_original_with_an_active_credit_note_and_a_cancelled_or_half_created_one_does_not_count(
    self, session: AsyncSession, company: UUID, user: User, note: dict[str, Any], refused: bool
  ) -> None:
    outcome = await self.run(session, company, user, REVENUE, notes=(note,))
    assert (outcome.get("code") == "LINK_TX_INVOICE_CREDIT_NOTE") is refused
    assert outcome["ok"] is not refused

  async def test_refuses_a_carried_invoice_against_a_revenue_and_moms_voucher_writing_nothing(self, session: AsyncSession, company: UUID, user: User) -> None:
    payments = await count(session, "invoice_payments")
    outcome = await self.run(session, company, user, REVENUE, carried=True)
    assert outcome == {
      "ok": False,
      "code": "LINK_TX_INVOICE_SETTLEMENT_SIDE",
      "details": {"settlementSide": "ar_credit", "accountPrefix": "151", "entrySide": "credit"},
    }
    assert await pointer(session, self.tx) is None
    assert await count(session, "invoice_payments") == payments

  async def test_still_links_the_same_voucher_for_a_kontantmetod_invoice_never_booked(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await self.run(session, company, user, REVENUE)
    assert (outcome["ok"], outcome["dryRun"], outcome["result"]["invoiceStatus"]) == (True, True, "paid")

  async def test_links_a_carried_invoice_to_its_clearing(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await self.run(session, company, user, CLEARING, carried=True)
    assert (outcome["ok"], outcome["dryRun"]) == (True, True)


class TestTheBankLegMustHaveRoomForTheRow:
  """GitHub #3507: a second Swish payment of 2 800 against the verifikat whose 1930 line (2 800) a first payment already
  settles."""

  async def rows(self, session: AsyncSession, company: UUID, user: User, *, held: bool, bound: bool = False) -> tuple[UUID, UUID]:
    je = await voucher(session, company, user, [("1930", 2800, 0), ("3001", 0, 2800)], number=17, on=date(2026, 10, 5))
    account = await insert_cash_account(session, company, ledger_account="1930") if bound else None
    async with replica(session):
      if held:
        await insert_transaction(session, company, user.id, amount=2800, tx_date=date(2026, 10, 1), journal_entry_id=je, cash_account_id=account)
      return await insert_transaction(session, company, user.id, amount=2800, tx_date=date(2026, 10, 1)), je

  @pytest.fixture
  def taught(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def learn(_session: Any, company_id: Any, bank_link: Any, teaching: str) -> dict[str, Any]:
      calls.append((company_id, bank_link, teaching))
      return {"outcome": "failed"}

    monkeypatch.setattr(link_learning, "learn_from_bank_link", learn)
    return calls

  @pytest.mark.parametrize("dry_run", [False, True])
  async def test_refuses_the_second_row_with_voucher_bank_leg_consumed_and_what_is_left(
    self, session: AsyncSession, company: UUID, user: User, dry_run: bool
  ) -> None:
    t, je = await self.rows(session, company, user, held=True)
    outcome = await link(session, company, user, t, je, dry_run=dry_run)
    assert (outcome["ok"], outcome["code"]) == (False, "VOUCHER_BANK_LEG_CONSUMED")
    reason = outcome["details"].pop("reason")
    assert "Verifikat A17 bokför 2800 på 1930" in reason
    assert outcome["details"] == {"booked": 2800, "held": 2800, "remaining": 0}
    assert await pointer(session, t) is None

  async def test_counts_a_row_bound_to_the_ledger_a_legacy_row_without_a_cash_account_settles_on(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t, je = await self.rows(session, company, user, held=True, bound=True)
    outcome = await link(session, company, user, t, je)
    assert (outcome["ok"], outcome["code"]) == (False, "VOUCHER_BANK_LEG_CONSUMED")
    assert await pointer(session, t) is None

  async def test_links_the_row_when_nobody_else_holds_the_bank_leg(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, je = await self.rows(session, company, user, held=False)
    outcome = await link(session, company, user, t, je)
    assert outcome["ok"] is True
    assert (outcome["result"]["journalEntryId"], outcome["result"]["voucherLabel"]) == (str(je), "A-17")
    assert await pointer(session, t) == je

  async def test_teaches_the_bank_text_from_the_verifikat_the_caller_named_at_once(
    self, session: AsyncSession, company: UUID, user: User, taught: list[tuple[Any, ...]]
  ) -> None:
    t, je = await self.rows(session, company, user, held=False)
    assert (await link(session, company, user, t, je))["ok"] is True
    assert taught == [(company, {"transactionId": str(t), "journalEntryId": str(je)}, "explicit")]

  async def test_teaches_nothing_from_a_dry_run(self, session: AsyncSession, company: UUID, user: User, taught: list[tuple[Any, ...]]) -> None:
    t, je = await self.rows(session, company, user, held=False)
    outcome = await link(session, company, user, t, je, dry_run=True)
    assert (outcome["ok"], outcome["dryRun"]) == (True, True)
    assert taught == []


class TestThePaymentPlan:
  async def row(self, session: AsyncSession, company: UUID, user: User, amount: int) -> UUID:
    async with replica(session):
      return await insert_transaction(session, company, user.id, amount=amount, tx_date=date(2026, 6, 11))

  async def rounded(self, session: AsyncSession, company: UUID, user: User, lines: list[Any]) -> tuple[UUID, UUID, UUID]:
    """An invoice of 999,75 whose own verifikat booked 1510 at 1 000 and the öre on 3740; the row is 1 000."""
    issue = await voucher(session, company, user, [("1510", 1000, 0), ("3740", 0, Decimal("0.25")), ("3001", 0, Decimal("999.75"))], number=1)
    invoice = await insert_invoice(session, company, user.id, total=Decimal("999.75"), journal_entry_id=issue)
    return await self.row(session, company, user, 1000), await voucher(session, company, user, lines, number=2), invoice

  async def payment_row(self, session: AsyncSession, company: UUID, user: User, invoice: UUID, je: UUID, amount: int) -> None:
    async with replica(session):
      await session.execute(
        text("""
          INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, journal_entry_id)
          VALUES (:u, :c, :i, '2026-06-11', :amount, 'SEK', :je)
        """),
        {"u": user.id, "c": company, "i": invoice, "je": je, "amount": amount},
      )

  async def test_refuses_a_bank_row_larger_than_what_the_invoice_owes_before_anything_is_written(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t = await self.row(session, company, user, 1500)
    je = await voucher(session, company, user, [("1930", 1500, 0), ("1510", 0, 1500)])
    invoice = await insert_invoice(session, company, user.id, total=1000)
    outcome = await link(session, company, user, t, je, invoice)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")
    assert (outcome["details"]["remaining_amount"], outcome["details"]["excess"]) == (1000, 500)
    assert await pointer(session, t) is None
    stored = (await session.execute(text("SELECT status, paid_amount, remaining_amount FROM invoices WHERE id = :i"), {"i": invoice})).one()
    assert tuple(stored) == ("sent", 0, 1000)

  async def test_settles_a_rounded_invoice_in_full_when_the_row_and_the_verifikat_clear_what_1510_carries(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert (outcome["ok"], outcome["dryRun"]) == (True, True)
    result = outcome["result"]
    assert (result["invoiceStatus"], result["paidAmount"], result["remainingAmount"]) == ("paid", Decimal("999.75"), 0)

  async def test_plans_against_the_remainder_when_what_1510_carries_cannot_be_read(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])

    async def timeout(*_args: Any) -> Any:
      raise RuntimeError("statement timeout")

    monkeypatch.setattr("api.transactions.link_journal_entry.carried_sek_of", timeout)
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_plans_against_the_remainder_when_another_invoices_row_already_uses_the_verifikats_151x_credit(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    other = await insert_invoice(session, company, user.id, total=400, invoice_number="F-other")
    await self.payment_row(session, company, user, other, je, 400)
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_settles_in_full_when_another_invoices_row_uses_part_of_the_verifikat_and_the_rest_is_what_1510_carries(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1400, 0), ("1510", 0, 1000), ("1510", 0, 400)])
    other = await insert_invoice(session, company, user.id, total=400, invoice_number="F-other")
    await self.payment_row(session, company, user, other, je, 400)
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert outcome["ok"] is True, outcome
    result = outcome["result"]
    assert (result["invoiceStatus"], result["paidAmount"], result["remainingAmount"]) == ("paid", Decimal("999.75"), 0)

  async def test_plans_against_the_remainder_when_the_invoice_already_has_a_row_on_the_verifikat(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1000, 0), ("1510", 0, 1000)])
    await self.payment_row(session, company, user, invoice, je, 500)

    async def carries(*_args: Any) -> Decimal:
      return Decimal(1000)  # the TS's queued answer: what 1510 carries already counts the row

    monkeypatch.setattr("api.transactions.link_journal_entry.carried_sek_of", carries)
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")

  async def test_does_not_count_a_1513_credit_as_clearing_what_1510_carries(self, session: AsyncSession, company: UUID, user: User) -> None:
    t, je, invoice = await self.rounded(session, company, user, [("1930", 1000, 0), ("1510", 0, 400), ("1513", 0, 600)])
    outcome = await link(session, company, user, t, je, invoice, dry_run=True)
    assert (outcome["ok"], outcome["code"]) == (False, "MATCH_AMOUNT_EXCEEDS_REMAINING")


class TestTheBookingReview:
  """Not in the TS file: accounted#130 step 2, linking books the row on the verifikat's lines."""

  RULE_LINES = (("1930", 0, 800), ("6110", 800, 0))

  @pytest.fixture
  def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    asked: list[tuple[Any, ...]] = []

    async def match(_session: Any, _company: Any, rows: Any, lines: Any, rules: Any) -> list[dict[str, Any]]:
      asked.append(([str(row["id"]) for row in rows], sorted((line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines)))
      return [{"id": str(rule["id"])} for rule in rules]

    monkeypatch.setattr(link_journal_entry, "match_booking_of_rows", match)
    return asked

  async def rule(self, session: AsyncSession, company: UUID, user: User) -> str:
    return str(
      (
        await session.execute(
          text("""
            INSERT INTO booking_review_rules (company_id, rule_id, version, accounts, created_by)
            VALUES (:c, gen_random_uuid(), 1, ARRAY['6110'], :u) RETURNING id
          """),
          {"c": company, "u": user.id},
        )
      ).scalar_one()
    )

  @pytest.mark.parametrize("actor", [CommitActor("api_key"), CommitActor("cron"), CommitActor("user", without_review=True)], ids=lambda a: a.type)
  async def test_refuses_a_row_a_rule_matches_when_no_person_has_the_verifikat_in_front_of_them(
    self, session: AsyncSession, company: UUID, user: User, asked: list[tuple[Any, ...]], actor: CommitActor
  ) -> None:
    rule = await self.rule(session, company, user)
    je, row = await entry(session, company, user), await tx(session, company, user)
    outcome = await run_with_actor(actor, lambda: link(session, company, user, row, je))
    assert outcome == {"ok": False, "code": "BOOKING_REVIEW_REQUIRED", "details": {"transaction_id": str(row), "matched_rules": [{"id": rule}]}}
    assert asked == [([str(row)], list(self.RULE_LINES))]
    assert await pointer(session, row) is None

  async def test_a_person_links_the_row(self, session: AsyncSession, company: UUID, user: User, asked: list[tuple[Any, ...]]) -> None:
    await self.rule(session, company, user)
    je, row = await entry(session, company, user), await tx(session, company, user)
    assert (await run_with_actor(CommitActor("user"), lambda: link(session, company, user, row, je)))["ok"] is True
    assert asked == []
    assert await pointer(session, row) == je

  async def test_a_company_without_rules_matches_nothing(self, session: AsyncSession, company: UUID, user: User, asked: list[tuple[Any, ...]]) -> None:
    je, row = await entry(session, company, user), await tx(session, company, user)
    assert (await run_with_actor(CommitActor("api_key"), lambda: link(session, company, user, row, je)))["ok"] is True
    assert asked == []
