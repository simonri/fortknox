"""Ports of three src/lib/invoices/__tests__ files whose subjects were ported early by invoicing.api.01/02:
invoice-payee.test.ts (10), invoice-payment-row.test.ts (10) and invoice-register-coverage.test.ts (9). The subjects
are api.invoices.payee, api.invoices.invoice_payment_row and api.invoices.register_coverage.

The TS queued PostgREST results on a mocked client and read the builder calls back (findCalls). Here the cash
accounts, invoices, payment rows and verifikat are rows of the company and the subjects run their own SQL; a queued
row is a row the test writes, a queued `{ error }` is a statement the database refuses (Statements.refuse), and a
findCalls assertion reads the statements the session sent (Statements.sql) or the row the write left. Cases that only
asserted a PostgREST filter assert that a row outside the filter is not found.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.service import BookkeepingDatabaseError
from api.invoices import payee as payee_module
from api.invoices.invoice_payment_row import record_invoice_payment_row, remove_invoice_payment_row
from api.invoices.payee import (
  PaymentAccountResult,
  resolve_invoice_payee_choice,
  resolve_invoice_payment_account,
  resolve_invoice_settlement_account,
  snapshot_invoice_payee,
)
from api.invoices.register_coverage import (
  INVOICE_ENGINE_SOURCE_TYPES,
  NO_INVOICE_REGISTER_COVERAGE,
  fetch_invoice_register_coverage,
  has_pre_register_ar_in_period,
)
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry, tx
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import insert_entry, insert_period
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs


class Statements:
  """The statements the session sends; `refuse` makes the database refuse those that match a pattern."""

  def __init__(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sql: list[str] = []
    self._refused: list[tuple[str, str, str | None]] = []
    original = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      sql = str(statement)
      self.sql.append(sql)
      for pattern, message, code in self._refused:
        if re.search(pattern, sql):
          orig = Exception(message)
          orig.sqlstate = code  # type: ignore[attr-defined]
          orig.message = message  # type: ignore[attr-defined]
          raise DBAPIError(sql, None, orig)
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)

  @contextmanager
  def refuse(self, pattern: str, message: str = "boom", code: str | None = None) -> Iterator[None]:
    entry = (pattern, message, code)
    self._refused.append(entry)
    try:
      yield
    finally:
      self._refused.remove(entry)

  def count(self, pattern: str) -> int:
    return sum(1 for s in self.sql if re.search(pattern, s))


@pytest.fixture
def statements(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Statements:
  return Statements(session, monkeypatch)


# ============================================================
# invoice-payee.test.ts
# ============================================================


async def insert_cash_account(session: AsyncSession, company: UUID, **overrides: Any) -> str:
  """The TS's account(): a manual SEK bankgiro account on 1931, enabled and marked as an invoice payee."""
  values: dict[str, Any] = {
    "id": uuid4(),
    "company_id": company,
    "bank_name": "Testbanken",
    "bankgiro": "5050-1055",
    "invoice_payee": True,
    "name": "Sparkonto",
    "currency": "SEK",
    "ledger_account": "1931",
    "enabled": True,
    "is_primary": False,
    "source": "manual",
    **overrides,
  }
  await session.execute(text(f"INSERT INTO cash_accounts ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return str(values["id"])


async def update_account(session: AsyncSession, account_id: str, **values: Any) -> None:
  sets = ", ".join(f"{k} = :{k}" for k in values)
  await session.execute(text(f"UPDATE cash_accounts SET {sets} WHERE id = :id"), {"id": account_id, **values})


@pytest.mark.asyncio
class TestResolveInvoicePayeeChoice:
  async def test_no_choice_clears_both_columns_without_touching_the_database(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    result = await resolve_invoice_payee_choice(session, company, "SEK", None)
    assert (result.ok, result.fields) == (True, {"payment_cash_account_id": None, "payment_details": None})
    assert statements.count("cash_accounts") == 0

  async def test_rejects_an_account_that_is_foreign_disabled_not_a_payee_or_unusable(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    other = await insert_period(session, company, user.id)  # any uuid that is not a cash account of the company
    result = await resolve_invoice_payee_choice(session, company, "SEK", str(other))
    assert (result.ok, result.code, result.details["reason"]) == (False, "INVOICE_PAYEE_ACCOUNT_INVALID", "not_found")

    account = await insert_cash_account(session, company, enabled=False)
    assert (await resolve_invoice_payee_choice(session, company, "SEK", account)).details["reason"] == "disabled"

    await update_account(session, account, enabled=True, invoice_payee=False)
    assert (await resolve_invoice_payee_choice(session, company, "SEK", account)).details["reason"] == "not_payee"

    # A PSP clearing row (Stripe 1686) is never a payee, whatever its flags say. The database refuses a payee on 1686
    # (the INVOICE_PAYEE_ACCOUNT_INVALID check), so the read serves the TS's row with the clearing account.
    await update_account(session, account, invoice_payee=True)
    real_load = payee_module._load_payee_account

    async def clearing_row(*args: Any) -> dict[str, Any] | None:
      row = await real_load(*args)
      return None if row is None else {**row, "ledger_account": "1686"}

    with monkeypatch.context() as patch:
      patch.setattr(payee_module, "_load_payee_account", clearing_row)
      assert (await resolve_invoice_payee_choice(session, company, "SEK", account)).details["reason"] == "not_bank_account"

    # Bankgiro only: fine for SEK, not for EUR (needs an IBAN).
    assert (await resolve_invoice_payee_choice(session, company, "EUR", account)).details["reason"] == "unusable_for_currency"

  async def test_freezes_the_account_payee_fields_on_a_valid_choice(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await insert_cash_account(session, company, payee_iban="se45 5000 0000 0583 9825 7466")
    # Another company's account of the same shape is not found: the read is scoped to the company.
    from api.tests.tenancy.conftest import make_company

    other_company = await make_company(session, user, name="Annat AB")
    foreign = await insert_cash_account(session, other_company)
    assert (await resolve_invoice_payee_choice(session, company, "SEK", foreign)).details["reason"] == "not_found"

    result = await resolve_invoice_payee_choice(session, company, "SEK", account)
    assert result.ok is True
    assert result.fields is not None
    assert result.fields["payment_cash_account_id"] == account
    details = result.fields["payment_details"]
    assert (details["bank_name"], details["bankgiro"], details["iban"], details["plusgiro"]) == ("Testbanken", "5050-1055", "SE4550000000058398257466", None)


@pytest.mark.asyncio
class TestSnapshotInvoicePayee:
  async def test_leaves_an_invoice_without_a_chosen_account_alone(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    result = await snapshot_invoice_payee(session, company, {"id": "inv-1", "currency": "SEK", "payment_cash_account_id": None, "payment_details": None})
    assert (result.ok, result.payee) == (True, None)
    assert statements.count("cash_accounts") == 0

  async def test_skips_credit_notes_and_quotes_even_with_a_stale_account(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    result = await snapshot_invoice_payee(
      session,
      company,
      {"id": "kr-1", "currency": "SEK", "payment_cash_account_id": str(uuid4()), "credited_invoice_id": "inv-1", "payment_details": {"bankgiro": "5050-1055"}},
    )
    assert (result.ok, result.payee) == (True, {"bankgiro": "5050-1055"})
    assert statements.count("cash_accounts") == 0

  async def test_refreshes_and_persists_the_payee_from_the_account_as_it_is_at_issue(self, session: AsyncSession, company: UUID, user: User) -> None:
    account = await insert_cash_account(session, company, plusgiro="123456-7")
    invoice_id = await insert_invoice(session, company, user.id, payment_cash_account_id=account)
    await session.execute(text("UPDATE invoices SET payment_details = CAST(:p AS jsonb) WHERE id = :id"), {"p": '{"bankgiro": "5050-1055"}', "id": invoice_id})
    result = await snapshot_invoice_payee(
      session, company, {"id": str(invoice_id), "currency": "SEK", "payment_cash_account_id": account, "payment_details": {"bankgiro": "5050-1055"}}
    )
    assert result.ok is True
    assert result.payee is not None
    assert (result.payee["bankgiro"], result.payee["plusgiro"]) == ("5050-1055", "123456-7")
    stored = (await session.execute(text("SELECT payment_details FROM invoices WHERE id = :id"), {"id": invoice_id})).scalar_one()
    assert stored["plusgiro"] == "123456-7"

  async def test_does_not_rewrite_an_unchanged_snapshot(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    payee = {
      "bank_name": "Testbanken",
      "clearing_number": None,
      "account_number": None,
      "bankgiro": "5050-1055",
      "plusgiro": None,
      "swish": None,
      "iban": None,
      "bic": None,
      "bank_code": None,
      "foreign_account_number": None,
    }
    account = await insert_cash_account(session, company)
    result = await snapshot_invoice_payee(
      session, company, {"id": str(uuid4()), "currency": "SEK", "payment_cash_account_id": account, "payment_details": payee}
    )
    assert result.ok is True
    assert statements.count(r"UPDATE invoices") == 0

  async def test_skips_a_credit_note_imported_without_a_link(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    account = await insert_cash_account(session, company)
    result = await snapshot_invoice_payee(
      session,
      company,
      {"id": str(uuid4()), "currency": "SEK", "payment_cash_account_id": account, "credited_invoice_id": None, "total": -500, "payment_details": None},
    )
    assert (result.ok, result.payee) == (True, None)
    assert statements.count(r"SELECT .* cash_accounts") == 0

  async def test_blocks_issue_when_the_chosen_account_can_no_longer_be_used(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    account = await insert_cash_account(session, company, invoice_payee=False)
    result = await snapshot_invoice_payee(
      session, company, {"id": str(uuid4()), "currency": "SEK", "payment_cash_account_id": account, "payment_details": None}
    )
    assert (result.ok, result.code) == (False, "INVOICE_SEND_PAYMENT_ACCOUNT_INVALID")
    assert statements.count(r"UPDATE invoices") == 0


@pytest.mark.asyncio
class TestResolveInvoiceSettlementAccount:
  async def primary(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1931", is_primary=True)

  async def test_books_on_the_primary_bank_account_without_a_chosen_account(self, session: AsyncSession, company: UUID) -> None:
    await self.primary(session, company)
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": None}) == "1931"

  async def test_books_on_the_only_enabled_sek_bank_account_when_no_primary_is_usable(self, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1940")
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": None}) == "1940"

  async def test_debits_the_chosen_accounts_ledger_account(self, session: AsyncSession, company: UUID) -> None:
    await self.primary(session, company)
    account = await insert_cash_account(session, company, ledger_account="1940")
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": account}) == "1940"

  async def test_falls_back_to_the_primary_when_the_chosen_row_is_gone_disabled_or_not_a_bank_account(self, session: AsyncSession, company: UUID) -> None:
    await self.primary(session, company)
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": str(uuid4())}) == "1931"
    account = await insert_cash_account(session, company, ledger_account="1940", enabled=False)
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": account}) == "1931"
    # Stripe clearing (1686) is cleared by the payout, never by a bank transfer.
    await update_account(session, account, enabled=True, invoice_payee=False, ledger_account="1686")
    assert await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": account}) == "1931"

  async def test_a_failed_read_raises(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    # A retry is cheap, a verifikat on the wrong account is a storno.
    for chosen in (str(uuid4()), None):
      with statements.refuse(r"cash_accounts", "boom"), pytest.raises(BookkeepingDatabaseError):
        await resolve_invoice_settlement_account(session, company, {"payment_cash_account_id": chosen})


@pytest.mark.asyncio
class TestResolveInvoicePaymentAccount:
  """crm#1823: a company with one account for customer receipts and another for expenses names the account a manual
  payment landed on."""

  @pytest_asyncio.fixture
  async def payee_1940(self, session: AsyncSession, company: UUID) -> str:
    """1930, 1931 (the primary) and 1935 enabled, 1686 enabled, and the disabled 1940, whose id is returned."""
    await insert_cash_account(session, company, ledger_account="1930")
    await insert_cash_account(session, company, ledger_account="1931", is_primary=True)
    await insert_cash_account(session, company, ledger_account="1935")
    await insert_cash_account(session, company, ledger_account="1686", invoice_payee=False)
    return await insert_cash_account(session, company, ledger_account="1940", enabled=False)

  async def test_without_a_named_account_answers_what_resolve_invoice_settlement_account_answers(
    self, session: AsyncSession, company: UUID, payee_1940: str
  ) -> None:
    assert await resolve_invoice_payment_account(session, company, {"payment_cash_account_id": None}, None) == PaymentAccountResult(account="1931")
    await update_account(session, payee_1940, enabled=True)
    assert await resolve_invoice_payment_account(session, company, {"payment_cash_account_id": payee_1940}, None) == PaymentAccountResult(account="1940")

  async def test_a_named_enabled_cash_account_wins_over_the_invoice_payee_and_the_primary(
    self, session: AsyncSession, company: UUID, payee_1940: str, statements: Statements
  ) -> None:
    await update_account(session, payee_1940, enabled=True)
    before = statements.count("SELECT .* cash_accounts")
    assert await resolve_invoice_payment_account(session, company, {"payment_cash_account_id": payee_1940}, "1935") == PaymentAccountResult(account="1935")
    # One read: neither the payee row nor the primary is asked.
    assert statements.count("SELECT .* cash_accounts") - before == 1

  @pytest.mark.parametrize(
    ("named", "reason"),
    [
      pytest.param("1932", "not_found", id="an_account_the_company_holds_no_cash_account_for"),
      pytest.param("1940", "disabled", id="a_disabled_account"),
      pytest.param("1686", "not_cash_ledger", id="a_psp_clearing_account_even_when_the_company_has_one_enabled"),
    ],
  )
  async def test_refuses_and_lists_the_ones_it_can_name(self, session: AsyncSession, company: UUID, payee_1940: str, named: str, reason: str) -> None:
    result = await resolve_invoice_payment_account(session, company, {}, named)
    assert (result.ok, result.code) == (False, "INVOICE_PAID_PAYMENT_ACCOUNT_INVALID")
    assert result.details == {"payment_account": named, "reason": reason, "available_payment_accounts": ["1930", "1931", "1935"]}

  async def test_a_failed_read_raises_instead_of_booking_on_a_guess(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    with statements.refuse(r"cash_accounts", "boom"), pytest.raises(BookkeepingDatabaseError):
      await resolve_invoice_payment_account(session, company, {}, "1931")


# ============================================================
# invoice-payment-row.test.ts
# ============================================================


async def payment_row(session: AsyncSession, row_id: str) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("""SELECT user_id::text, company_id::text, invoice_id::text, payment_date::text, amount, currency, exchange_rate,
                       journal_entry_id::text, transaction_id::text, notes, source, external_ref, link_basis, link_evidence
                  FROM invoice_payments WHERE id = :id"""),
        {"id": row_id},
      )
    )
    .mappings()
    .one()
  )
  return dict(row)


class PaymentWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user

  async def invoice(self, **columns: Any) -> str:
    return str(await insert_invoice(self.session, self.company, self.user.id, status="sent", invoice_number=f"F-{uuid4().hex[:6]}", **columns))

  async def entry(self) -> str:
    return str(await posted_entry(self.session, self.company, self.user))

  async def bank_entry(self) -> str:
    """A receipt verifikat debiting 1930: the bank anchor guard needs the bank row's settlement line on it."""
    return str(await posted_entry(self.session, self.company, self.user, [("1930", 1000, 0), ("1510", 0, 1000)]))

  def params(self, invoice: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {"userId": str(self.user.id), "companyId": str(self.company), "invoice": invoice, "paymentDate": "2026-08-28", **overrides}


@pytest.fixture
def payments(session: AsyncSession, company: UUID, user: User) -> PaymentWorld:
  return PaymentWorld(session, company, user)


@pytest.mark.asyncio
class TestRecordInvoicePaymentRow:
  async def test_stores_the_applied_amount_not_the_cash_received(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice()
    je = await payments.entry()
    result = await record_invoice_payment_row(
      session,
      payments.params(
        {"id": invoice_id, "currency": "SEK", "exchange_rate": None, "paid_amount": 500},
        newPaidAmount=1734.75,
        journalEntryId=je,
        linkBasis={"basis": "user_created"},
      ),
    )
    assert result["ok"] is True
    assert await payment_row(session, result["id"]) == {
      "user_id": str(payments.user.id),
      "company_id": str(payments.company),
      "invoice_id": invoice_id,
      "payment_date": "2026-08-28",
      "amount": Decimal("1234.75"),
      "currency": "SEK",
      "exchange_rate": None,
      "journal_entry_id": je,
      "transaction_id": None,
      "notes": None,
      "source": None,
      "external_ref": None,
      "link_basis": "user_created",
      "link_evidence": None,
    }

  async def test_subtracts_the_prior_paid_amount_on_a_final_partial_rounded_to_the_ore(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice()
    result = await record_invoice_payment_row(
      session,
      payments.params(
        {"id": invoice_id, "currency": "SEK", "exchange_rate": None, "paid_amount": 1000}, newPaidAmount=1999.6, journalEntryId=await payments.entry()
      ),
    )
    assert (await payment_row(session, result["id"]))["amount"] == Decimal("999.60")

  async def test_treats_a_missing_prior_paid_amount_as_zero_and_defaults_currency_to_sek(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice()
    result = await record_invoice_payment_row(session, payments.params({"id": invoice_id}, newPaidAmount=12500, journalEntryId=await payments.entry()))
    row = await payment_row(session, result["id"])
    assert (row["amount"], row["currency"], row["exchange_rate"], row["transaction_id"], row["notes"]) == (Decimal(12500), "SEK", None, None, None)

  async def test_bank_match_carries_the_transaction_the_rate_used_and_the_note(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice(currency="USD", exchange_rate=Decimal("9.3"))
    je = await payments.bank_entry()
    tx_id = str(await tx(session, payments.company, payments.user, amount=1000, tx_date=date(2026, 5, 30)))
    result = await record_invoice_payment_row(
      session,
      payments.params(
        {"id": invoice_id, "currency": "USD", "exchange_rate": 9.3, "paid_amount": 0},
        paymentDate="2026-05-30",
        newPaidAmount=95.69,
        journalEntryId=je,
        transactionId=tx_id,
        exchangeRate=10.45,
        notes="Manuell kurs 10,45",
        linkBasis={"basis": "user_confirmed", "evidence": {"rule_id": "auto_reference", "score": 0.9}},
        # Its provenance is the bank, so a case invoice reports it to the collections provider.
        source="bank",
        externalRef="bank-ref-1",
      ),
    )
    assert result["ok"] is True
    row = await payment_row(session, result["id"])
    assert row == {
      "user_id": str(payments.user.id),
      "company_id": str(payments.company),
      "invoice_id": invoice_id,
      "payment_date": "2026-05-30",
      "amount": Decimal("95.69"),
      "currency": "USD",
      "exchange_rate": Decimal("10.45"),
      "journal_entry_id": je,
      "transaction_id": tx_id,
      "notes": "Manuell kurs 10,45",
      "source": "bank",
      "external_ref": "bank-ref-1",
      # Why the payment is linked: the door's basis and what it saw.
      "link_basis": "user_confirmed",
      "link_evidence": {"rule_id": "auto_reference", "score": 0.9},
    }

  async def test_an_explicit_null_exchange_rate_is_stored_as_null(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice(exchange_rate=Decimal("9.3"))
    tx_id = str(await tx(session, payments.company, payments.user, amount=100))
    result = await record_invoice_payment_row(
      session,
      payments.params(
        {"id": invoice_id, "currency": "SEK", "exchange_rate": 9.3, "paid_amount": 0},
        newPaidAmount=100,
        journalEntryId=await payments.bank_entry(),
        transactionId=tx_id,
        exchangeRate=None,
      ),
    )
    row = await payment_row(session, result["id"])
    assert (row["exchange_rate"], row["transaction_id"]) == (None, tx_id)

  async def test_surfaces_the_postgres_sqlstate_so_a_caller_can_map_a_unique_violation(self, session: AsyncSession, payments: PaymentWorld) -> None:
    invoice_id = await payments.invoice()
    je = await payments.entry()
    first = await record_invoice_payment_row(session, payments.params({"id": invoice_id}, newPaidAmount=100, journalEntryId=je))
    assert first["ok"] is True
    # The same verifikat on the same invoice twice: idx_invoice_payments_je_inv_unique.
    result = await record_invoice_payment_row(session, payments.params({"id": invoice_id}, newPaidAmount=100, journalEntryId=je))
    assert result["ok"] is False
    assert result["code"] == "23505"
    assert "duplicate key value" in result["error"]

  async def test_reports_an_insert_failure_instead_of_throwing(self, session: AsyncSession, payments: PaymentWorld, statements: Statements) -> None:
    invoice_id = await payments.invoice()
    je = await payments.entry()
    with statements.refuse(r"INSERT INTO invoice_payments", "rls"):
      result = await record_invoice_payment_row(session, payments.params({"id": invoice_id}, newPaidAmount=100, journalEntryId=je))
    assert result == {"ok": False, "error": "rls"}


@pytest.mark.asyncio
class TestRemoveInvoicePaymentRow:
  async def test_deletes_by_id_and_company_and_reports_success(self, session: AsyncSession, payments: PaymentWorld, statements: Statements) -> None:
    invoice_id = await payments.invoice()
    created = await record_invoice_payment_row(session, payments.params({"id": invoice_id}, newPaidAmount=100, journalEntryId=await payments.entry()))
    with capture_logs() as logs:
      assert await remove_invoice_payment_row(session, payments.company, created["id"]) is True
    assert statements.count(r"DELETE FROM invoice_payments WHERE id = .* AND company_id = ") == 1
    assert (await session.execute(text("SELECT count(*) FROM invoice_payments WHERE id = :id"), {"id": created["id"]})).scalar_one() == 0
    assert [entry for entry in logs if entry["log_level"] == "error"] == []

  async def test_logs_a_failed_rollback_at_error_level_with_the_row_id_and_never_throws(
    self, session: AsyncSession, company: UUID, statements: Statements, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    with statements.refuse(r"DELETE FROM invoice_payments", "permission denied"), capture_logs() as logs:
      assert await remove_invoice_payment_row(session, company, "ip-1") is False
    [entry] = [e for e in logs if e["log_level"] == "error"]
    assert "stranded" in entry["event"]
    assert (entry["error"], entry["companyId"], entry["invoicePaymentId"]) == ("permission denied", str(company), "ip-1")

  async def test_is_a_no_op_without_a_row_id(self, session: AsyncSession, company: UUID, statements: Statements) -> None:
    assert await remove_invoice_payment_row(session, company, None) is True
    assert statements.count("invoice_payments") == 0


# ============================================================
# invoice-register-coverage.test.ts
# ============================================================


class Register:
  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.period: UUID | None = None

  async def invoice(self, invoice_date: date, status: str = "sent", **columns: Any) -> None:
    await insert_invoice(self.session, self.company, self.user.id, status=status, invoice_number=f"F-{uuid4().hex[:6]}", invoice_date=invoice_date, **columns)

  async def ar_debit(self, entry_date: date, *, source_type: str = "manual", period: UUID | None = None, account: str = "1510", debit: bool = True) -> None:
    if period is None:
      if self.period is None:
        self.period = await insert_period(self.session, self.company, self.user.id)
      period = self.period
    lines = [(account, 1000, 0), ("3001", 0, 1000)] if debit else [("1930", 1000, 0), (account, 0, 1000)]
    await insert_entry(self.session, self.company, self.user.id, period, lines, entry_date=entry_date, source_type=source_type)


@pytest.fixture
def register(session: AsyncSession, company: UUID, user: User) -> Register:
  return Register(session, company, user)


@pytest.mark.asyncio
class TestFetchInvoiceRegisterCoverage:
  async def test_returns_no_coverage_when_the_register_is_empty_without_probing_the_journal(
    self, session: AsyncSession, company: UUID, register: Register, statements: Statements
  ) -> None:
    # Drafts must not anchor the boundary, and only fakturor count.
    await register.invoice(date(2026, 1, 5), status="draft")
    await register.invoice(date(2026, 1, 6), document_type="proforma")
    assert await fetch_invoice_register_coverage(session, company) == NO_INVOICE_REGISTER_COVERAGE
    assert statements.count("journal_entries") == 0

  async def test_flags_pre_register_invoices_when_a_non_engine_ar_debit_predates_the_first_invoice(
    self, session: AsyncSession, company: UUID, register: Register
  ) -> None:
    await register.invoice(date(2026, 7, 19))
    # Neither engine writes nor credits of 1510 count; only the manual debit does.
    await register.ar_debit(date(2026, 3, 1), source_type="invoice_created")
    await register.ar_debit(date(2026, 3, 2), source_type="storno")
    await register.ar_debit(date(2026, 3, 3), debit=False)
    assert await fetch_invoice_register_coverage(session, company) == {"covers_from": "2026-07-19", "has_pre_register_invoices": False}
    await register.ar_debit(date(2026, 3, 4), account="1513")
    assert await fetch_invoice_register_coverage(session, company) == {"covers_from": "2026-07-19", "has_pre_register_invoices": True}

  async def test_reports_full_coverage_when_no_ar_debit_predates_the_first_invoice(self, session: AsyncSession, company: UUID, register: Register) -> None:
    await register.invoice(date(2026, 1, 2))
    await register.ar_debit(date(2026, 3, 1))
    assert await fetch_invoice_register_coverage(session, company) == {"covers_from": "2026-01-02", "has_pre_register_invoices": False}

  async def test_degrades_to_unknown_when_the_ar_probe_errors(self, session: AsyncSession, company: UUID, register: Register, statements: Statements) -> None:
    await register.invoice(date(2026, 7, 19))
    with statements.refuse(r"FROM journal_entries", "statement timeout"):
      assert await fetch_invoice_register_coverage(session, company) == NO_INVOICE_REGISTER_COVERAGE

  async def test_degrades_to_unknown_when_the_register_lookup_errors(
    self, session: AsyncSession, company: UUID, register: Register, statements: Statements
  ) -> None:
    await register.invoice(date(2026, 7, 19))
    with statements.refuse(r"FROM invoices", "connection reset"):
      assert await fetch_invoice_register_coverage(session, company) == NO_INVOICE_REGISTER_COVERAGE


@pytest.mark.asyncio
class TestHasPreRegisterArInPeriod:
  async def test_requires_pre_register_ar_activity_inside_the_given_period(self, session: AsyncSession, company: UUID, user: User, register: Register) -> None:
    await register.invoice(date(2026, 7, 19))
    earlier = await insert_period(session, company, user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
    current = await insert_period(session, company, user.id)
    await register.ar_debit(date(2025, 6, 1), period=earlier)
    assert await has_pre_register_ar_in_period(session, company, str(current)) is False

  async def test_is_true_when_flagged_activity_exists_inside_the_period(self, session: AsyncSession, company: UUID, user: User, register: Register) -> None:
    await register.invoice(date(2026, 7, 19))
    current = await insert_period(session, company, user.id)
    await register.ar_debit(date(2026, 3, 1), period=current)
    assert await has_pre_register_ar_in_period(session, company, str(current)) is True

  async def test_skips_the_period_probe_entirely_when_the_company_is_not_flagged(
    self, session: AsyncSession, company: UUID, user: User, register: Register, statements: Statements
  ) -> None:
    await register.invoice(date(2026, 1, 2))
    current = await insert_period(session, company, user.id)
    assert await has_pre_register_ar_in_period(session, company, str(current)) is False
    assert statements.count(r"fiscal_period_id = CAST") == 0


class TestInvoiceEngineSourceTypes:
  def test_covers_every_source_type_the_invoice_engine_writes(self) -> None:
    """Scans the Python writers (the ports of invoice-entries.ts, reminder-fee-entries.ts, rot-rut-entries.ts and
    storno-service.ts) instead of trusting the list."""
    root = Path(__file__).resolve().parents[2] / "bookkeeping"
    written: set[str] = set()
    for name in ("invoice_entries.py", "reminder_fee_entries.py", "rot_rut_entries.py", "storno_service.py"):
      written.update(re.findall(r"\"source_type\": \"([a-z_]+)\"", (root / name).read_text()))
    assert written
    assert sorted(t for t in written if t not in INVOICE_ENGINE_SOURCE_TYPES) == []
