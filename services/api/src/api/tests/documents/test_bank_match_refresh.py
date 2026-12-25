"""Port of src/lib/documents/bank-match/__tests__/refresh.test.ts.

The reading loader is faked as the TS mocked it (vi.mock of reading/load.ts; api.documents.reading.load is still
documents.api.05's stub). Everything else runs on real rows: the items, the bank rows, the supplier card, the card
accounts; where the TS asserted a read's filters, a row outside them shows the filter. The cases where an invoice
borrows the card of the receipt it came with run the real pairing (lib/inkorg/pairs-read.ts and pairs.ts, documents
.api.07) on the mail's rows.
"""

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from api.agent.inbox_bank_match import INBOX_BANK_MATCH_RULES
from api.common.js_json import js_stringify, to_js_value
from api.currency import riksbanken
from api.documents import inkorg_pairs_read, repository
from api.documents.bank_match.refresh import (
  ITEMS_REFRESHED_PER_ARRIVAL,
  OPEN_ITEMS_SCANNED,
  RIVALS_READ,
  BankMatchRefreshDeps,
  BankMatchRefreshRules,
  may_be_paid_by,
  refresh_inbox_bank_matches_for_transactions,
  refresh_inbox_item_bank_match,
)
from api.documents.inbox_bank_match import bank_match_check_key, bank_match_source_key
from api.documents.reading import load as reading_load
from api.documents.reading.resolve import AGENT_READING_CONFIDENCE
from api.invoices.peppol_reading import peppol_reader
from api.invoices.supplier_invoice_matching import find_supplier_invoice_match
from api.tests.banking.conftest import replica
from api.tests.documents.conftest import insert_doc, row, rows, seed
from api.tests.documents.reading_fixtures import fake_seller_country, peppol_invoice_json
from api.tests.documents.test_inbox_bank_match import bank_row as proposal_bank_row
from api.tests.documents.test_reading_load import insert_peppol
from api.tests.fixtures.pg import Seeded, insert_cash_account
from api.transactions.giro_counterparty import counterparty_giro_digits, giro_key
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The bank feed's bankgiro pass at the pin reads the row's counterparty giro against the invoice's payee giro and the
# supplier card's (as in test_bank_match_decide.py); the Python matcher is at the old pin until invoicing.delta.17.
HEAD_GIRO_PASS = pytest.mark.needs_stub("api.invoices.supplier_invoice_matching.find_supplier_invoice_match (invoicing.delta.17)")

RULES = BankMatchRefreshRules(match_supplier_invoice=find_supplier_invoice_match, counterparty_giro_digits=counterparty_giro_digits, giro_key=giro_key)

READ = {
  "supplier": {"name": "Kontorsbolaget AB"},
  "invoice": {"invoiceDate": "2026-09-01", "dueDate": "2026-09-30", "currency": "SEK", "paymentReference": "4711000123"},
  "totals": {"total": 1250},
}


def reading(fields: dict[str, Any]) -> dict[str, Any]:
  return {
    "document_id": "doc-1",
    "inbox_item_id": "item-1",
    "fields": {name: {"value": value, "source": "vision", "evidence": "trolig"} for name, value in fields.items()},
    "door": {"intake_source": "upload", "sender": None, "received_at": None},
    "notes": [],
  }


INVOICE_READING = reading(
  {
    "document_type": "supplier_invoice",
    "seller_name": "Kontorsbolaget AB",
    "amount_due_for_payment": 1250,
    "invoice_currency_code": "SEK",
    "remittance_information": "4711000123",
    "invoice_issue_date": "2026-09-01",
    "payment_due_date": "2026-09-30",
  }
)


class Reader:
  """loadDocumentReading as the TS mocked it: one answer for every item, or one per item id; an Exception raises."""

  def __init__(self) -> None:
    self.answer: Any = INVOICE_READING
    self.by_item: dict[str, Any] = {}
    self.fail_once = False
    self.calls: list[str] = []

  async def __call__(self, _session: AsyncSession, _company_id: Any, target: dict[str, Any], _peppol_reader: Any = None) -> dict[str, Any]:
    item_id = str(target["item"]["id"])
    self.calls.append(item_id)
    if self.fail_once:
      self.fail_once = False
      raise RuntimeError("unreadable")
    answer = self.by_item.get(item_id, self.answer)
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Reader:
  fake = Reader()
  # The TS vi.mock'ed lib/documents/reading/load for the whole file.
  monkeypatch.setattr(reading_load, "load_document_reading", fake)
  return fake


class Rates:
  def __init__(self) -> None:
    self.calls: list[tuple[str, str]] = []

  async def __call__(self, currency: str, iso_date: str) -> float:
    self.calls.append((currency, iso_date))
    return 10.5


@pytest.fixture
def rates() -> Rates:
  return Rates()


def deps(rates: Rates | None = None, **overrides: Any) -> BankMatchRefreshDeps:
  return BankMatchRefreshDeps(**{"today": "2026-10-16", "rate_for": rates, **overrides})


async def item(session: AsyncSession, seeded: Seeded, **columns: Any) -> str:
  """An inbox item as the TS itemRow() reads, with a document of its own."""
  doc = columns.pop("document_id", None) or await insert_doc(session, seeded)
  values: dict[str, Any] = {
    "status": "received",
    "source": "upload",
    "extracted_data": READ,
    "created_at": datetime(2026, 9, 2, 8, tzinfo=UTC),
    **columns,
  }
  values["extracted_data"] = json.dumps(values["extracted_data"])
  names = ", ".join(values)
  params = ", ".join(f"CAST(:{k} AS jsonb)" if k == "extracted_data" else f":{k}" for k in values)
  sql = f"INSERT INTO invoice_inbox_items (company_id, user_id, document_id, {names}) VALUES (:c, :u, :d, {params}) RETURNING id"
  return str((await session.execute(text(sql), {"c": seeded.company_id, "u": seeded.user_id, "d": doc, **values})).scalar_one())


async def item_row(session: AsyncSession, item_id: str) -> dict[str, Any]:
  found = await row(session, "SELECT * FROM invoice_inbox_items WHERE id = :i", i=UUID(item_id))
  assert found is not None
  return found


async def check_key_of(session: AsyncSession, item_id: str) -> str:
  return bank_match_check_key(await item_row(session, item_id))


async def stamp(session: AsyncSession, item_id: str, **columns: Any) -> None:
  """Write a standing answer onto the item (the TS itemRow overrides of the bank_match_* columns)."""
  sets = ", ".join(f"{k} = :{k}" for k in columns)
  await session.execute(text(f"UPDATE invoice_inbox_items SET {sets} WHERE id = :id"), {**columns, "id": UUID(item_id)})


async def bank_row(session: AsyncSession, seeded: Seeded, **overrides: Any) -> str:
  """The TS refresh bankRow(): -1250 kr on 2026-09-25 carrying the OCR, the text 'Betalning' and no merchant."""
  return await proposal_bank_row(session, seeded, **{"description": "Betalning", "original_description": "Betalning", "merchant_name": None, **overrides})


def decision(transaction_id: str, basis: str, level: str) -> dict[str, Any]:
  return {"transaction_id": transaction_id, "basis": basis, "evidence_level": level}


def fetch_fails_on(monkeypatch: pytest.MonkeyPatch, needle: str) -> None:
  real = repository.fetch

  async def fetch(session: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
    if needle in sql:
      return repository.Fetched(rows=[], error={"message": "boom"})
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", fetch)


def fetch_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  log: list[str] = []
  real = repository.fetch

  async def fetch(session: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
    log.append(sql)
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", fetch)
  return log


OPEN_QUEUE = "status = 'received' AND document_id IS NOT NULL"
OTHERS_ASKED = "CAST(bank_match_transaction_id AS text) = ANY"


class TestRefreshInboxItemBankMatch:
  async def test_records_the_bank_row_that_already_paid_the_item_as_a_proposal_with_its_basis_and_level(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    item_id = await item(session, seeded)
    tx = await bank_row(session, seeded)
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates))
    assert outcome == {"status": "updated", "decision": decision(tx, "rule_ocr_reference", "exakt")}
    written = await item_row(session, item_id)
    assert (str(written["bank_match_transaction_id"]), written["bank_match_basis"], written["bank_match_evidence_level"]) == (tx, "rule_ocr_reference", "exakt")
    assert written["bank_match_source_key"] == bank_match_check_key(written)
    assert isinstance(written["bank_match_checked_at"], datetime)
    # In this company only: the same item id asked for by another company is not found.
    other = await seed(session, name="Annat AB")
    assert await refresh_inbox_item_bank_match(session, other.company_id, item_id, RULES, deps(rates)) == {"status": "not_found"}

  async def test_never_writes_a_link_or_a_booking_only_the_bank_match_columns(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    item_id = await item(session, seeded)
    tx = await bank_row(session, seeded)
    before = await item_row(session, item_id)
    tx_before = await row(session, "SELECT * FROM transactions WHERE id = :t", t=UUID(tx))
    await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates))
    after = await item_row(session, item_id)
    assert [k for k in after if after[k] != before[k] and k != "updated_at"] == [k for k in after if k.startswith("bank_match_") and after[k] != before[k]]
    assert await row(session, "SELECT * FROM transactions WHERE id = :t", t=UUID(tx)) == tx_before
    assert await rows(session, "SELECT id FROM journal_entries WHERE company_id = :c", c=seeded.company_id) == []

  async def test_records_nothing_found_once_and_then_writes_nothing_while_the_answer_stands(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    item_id = await item(session, seeded)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": "updated", "decision": None}
    first = await item_row(session, item_id)
    assert (first["bank_match_transaction_id"], first["bank_match_basis"]) == (None, None)
    assert first["bank_match_checked_at"] is not None
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": "unchanged", "decision": None}
    assert (await item_row(session, item_id))["bank_match_checked_at"] == first["bank_match_checked_at"]

  async def test_an_answer_older_rules_wrote_is_written_again_with_the_rules_in_force_the_same_answer_or_not(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    item_id = await item(session, seeded)
    # The key a check stored before rules carried a version: the reading's fingerprint alone.
    await stamp(
      session,
      item_id,
      bank_match_checked_at=datetime(2026, 9, 2, 8, 1, tzinfo=UTC),
      bank_match_source_key=bank_match_source_key(await item_row(session, item_id)),
    )
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": "updated", "decision": None}
    assert (await item_row(session, item_id))["bank_match_source_key"] == await check_key_of(session, item_id)

  async def test_clears_a_proposal_whose_bank_row_is_no_longer_free(self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates) -> None:
    item_id = await item(session, seeded)
    tx = await bank_row(session, seeded, journal_entry_id=UUID(int=1))
    await stamp(
      session,
      item_id,
      bank_match_transaction_id=UUID(tx),
      bank_match_basis="rule_ocr_reference",
      bank_match_evidence_level="exakt",
      bank_match_checked_at=datetime(2026, 9, 2, 8, 1, tzinfo=UTC),
      bank_match_source_key=bank_match_source_key(await item_row(session, item_id)),
    )
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": "updated", "decision": None}
    assert (await item_row(session, item_id))["bank_match_transaction_id"] is None

  @pytest.mark.parametrize("state", ["converted", "paired", "processing", "missing"])
  async def test_reads_nothing_more_and_writes_nothing_for_an_item_that_is_closed_pending_or_not_found(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates, monkeypatch: pytest.MonkeyPatch, state: str
  ) -> None:
    tx = await bank_row(session, seeded)
    if state == "missing":
      item_id, expected = str(UUID(int=7)), "not_found"
    elif state == "processing":
      item_id, expected = await item(session, seeded, status="processing"), "pending"
    elif state == "paired":
      item_id, expected = await item(session, seeded, matched_transaction_id=UUID(tx)), "closed"
    else:
      item_id = await item(session, seeded)
      async with replica(session):
        await stamp(session, item_id, created_supplier_invoice_id=UUID(int=2))
      expected = "closed"
    log = fetch_log(monkeypatch)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": expected}
    assert len(log) == 1 and "FROM invoice_inbox_items" in log[0]
    assert reader.calls == []
    if state != "missing":
      assert (await item_row(session, item_id))["bank_match_checked_at"] is None


X_INVOICE_READ = {
  "documentKind": "supplier_invoice",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "dueDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
}
X_RECEIPT_READ = {
  "documentKind": "receipt",
  "supplier": {"name": "X Corp."},
  "invoice": {"invoiceNumber": "J0LVRPBD-0003", "invoiceDate": "2026-10-03", "currency": "SEK"},
  "totals": {"total": 83},
  "payment": {"method": "card", "cardLast4": "3667"},
}
X_READING = reading(
  {
    "document_type": "supplier_invoice",
    "seller_name": "X Corp.",
    "amount_due_for_payment": 83,
    "invoice_currency_code": "SEK",
    "invoice_issue_date": "2026-10-03",
    "payment_due_date": "2026-10-03",
  }
)
RECEIPT_READING = reading(
  {"document_type": "receipt", "seller_name": "X Corp.", "amount_due_for_payment": 83, "invoice_currency_code": "SEK", "invoice_issue_date": "2026-10-03"}
)
X_TODAY = "2026-10-19"


class Mail:
  """Records which items asked lib/inkorg/pairs-read.ts for their delivery siblings (the real read, documents.api.07),
  or makes that read fail as a failed sibling read did in the TS test."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fail: bool = False) -> None:
    self.asked: list[str] = []
    real = inkorg_pairs_read.read_delivery_siblings

    async def read_delivery_siblings(session: AsyncSession, company_id: Any, of: dict[str, Any]) -> Any:
      self.asked.append(str(of["id"]))
      if fail:
        raise RuntimeError("boom")
      return await real(session, company_id, of)

    monkeypatch.setattr(inkorg_pairs_read, "read_delivery_siblings", read_delivery_siblings)


class TestTheCardThePurchaseWasPaidWith:
  @pytest.fixture(autouse=True)
  def _x_reading(self, reader: Reader) -> None:
    reader.answer = X_READING

  async def x_invoice(self, session: AsyncSession, seeded: Seeded, **over: Any) -> str:
    return await item(
      session,
      seeded,
      **{"source": "email", "resend_email_id": "mail-x", "extracted_data": X_INVOICE_READ, "created_at": datetime(2026, 10, 3, 8, tzinfo=UTC), **over},
    )

  async def x_receipt(self, session: AsyncSession, seeded: Seeded, **over: Any) -> str:
    return await item(session, seeded, **{"source": "email", "resend_email_id": "mail-x", "extracted_data": X_RECEIPT_READ, **over})

  async def x_row(self, session: AsyncSession, seeded: Seeded) -> str:
    return await bank_row(
      session, seeded, date=date(2026, 10, 5), amount=-83, reference=None, description="X CORP. PAID FEATURES K3667", original_description=None
    )

  async def refresh(self, session: AsyncSession, seeded: Seeded, item_id: str) -> Any:
    return await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, BankMatchRefreshDeps(today=X_TODAY))

  async def test_an_invoice_borrows_the_card_of_the_receipt_it_came_with_the_row_naming_that_card_is_stark(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    mail = Mail(monkeypatch)
    invoice = await self.x_invoice(session, seeded)
    await self.x_receipt(session, seeded)
    tx = await self.x_row(session, seeded)
    outcome = await self.refresh(session, seeded, invoice)
    assert outcome == {"status": "updated", "decision": decision(tx, "rule_amount_date", "stark")}
    assert mail.asked == [invoice]

  async def test_without_the_receipt_the_same_row_is_trolig(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    Mail(monkeypatch)
    invoice = await self.x_invoice(session, seeded)
    tx = await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, invoice))["decision"] == decision(tx, "rule_amount_date", "trolig")

  async def test_a_receipt_from_another_mail_lends_no_card(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    Mail(monkeypatch)
    invoice = await self.x_invoice(session, seeded)
    await self.x_receipt(session, seeded, resend_email_id="another-mail")
    await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, invoice))["decision"]["evidence_level"] == "trolig"

  async def test_a_receipt_reads_its_own_card_and_needs_no_siblings(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch, reader: Reader
  ) -> None:
    mail = Mail(monkeypatch)
    reader.answer = RECEIPT_READING
    receipt = await self.x_receipt(session, seeded)
    tx = await self.x_row(session, seeded)
    outcome = await self.refresh(session, seeded, receipt)
    assert (outcome["decision"]["transaction_id"], outcome["decision"]["evidence_level"]) == (tx, "stark")
    assert mail.asked == []

  async def test_the_real_seller_name_the_bank_text_does_not_carry_the_receipts_card_alone_makes_it_trolig(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch, reader: Reader
  ) -> None:
    Mail(monkeypatch)
    real_name = {"name": "X Internet Unlimited Company"}
    reader.answer = reading(
      {
        "document_type": "supplier_invoice",
        "seller_name": "X Internet Unlimited Company",
        "amount_due_for_payment": 83,
        "invoice_currency_code": "SEK",
        "invoice_issue_date": "2026-10-03",
        "payment_due_date": "2026-10-03",
      }
    )
    invoice = await self.x_invoice(session, seeded, extracted_data={**X_INVOICE_READ, "supplier": real_name})
    await self.x_receipt(session, seeded, extracted_data={**X_RECEIPT_READ, "supplier": real_name})
    tx = await self.x_row(session, seeded)
    assert await self.refresh(session, seeded, invoice) == {"status": "updated", "decision": decision(tx, "rule_amount_date", "trolig")}
    # Without the receipt there is no card, and the name does not agree: nothing.
    alone = await seed(session, name="Ensam AB")
    lone_invoice = await self.x_invoice(session, alone, resend_email_id="mail-alone", extracted_data={**X_INVOICE_READ, "supplier": real_name})
    await self.x_row(session, alone)
    assert (await self.refresh(session, alone, lone_invoice))["decision"] is None

  async def test_a_sibling_read_that_fails_leaves_the_card_out_never_the_check(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    Mail(monkeypatch, fail=True)
    invoice = await self.x_invoice(session, seeded)
    await self.x_receipt(session, seeded)
    await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, invoice))["decision"]["evidence_level"] == "trolig"

  async def receipt_read_as(self, session: AsyncSession, seeded: Seeded, card: str) -> str:
    return await self.x_receipt(session, seeded, extracted_data={**X_RECEIPT_READ, "payment": {"method": "card", "cardLast4": card}})

  async def test_a_misread_number_turns_away_no_row_its_real_card_paid_no_card_so_name_and_amount_make_it_trolig(
    self, session: AsyncSession, seeded: Seeded, reader: Reader
  ) -> None:
    reader.answer = RECEIPT_READING
    misread = await self.receipt_read_as(session, seeded, "5905")
    # No registered card, no bank row prints 5905 as a card: the number is unknown.
    tx = await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, misread))["decision"] == decision(tx, "rule_amount_date", "trolig")

  async def test_a_number_one_digit_off_a_known_card_is_not_snapped_to_it_never_stark(self, session: AsyncSession, seeded: Seeded, reader: Reader) -> None:
    reader.answer = RECEIPT_READING
    off = await self.receipt_read_as(session, seeded, "3664")
    tx = await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, off))["decision"] == decision(tx, "rule_amount_date", "trolig")

  async def test_a_registered_company_card_still_contradicts_a_row_another_card_paid(self, session: AsyncSession, seeded: Seeded, reader: Reader) -> None:
    reader.answer = RECEIPT_READING
    card = await self.receipt_read_as(session, seeded, "1234")
    account = await insert_cash_account(session, seeded.company_id, "1930")
    await session.execute(text("UPDATE cash_accounts SET kind = 'card', ledger_account = '2480', card_last4 = ARRAY['1234'] WHERE id = :a"), {"a": account})
    # The row names card 3667; the read 1234 is the company's own card, so the row is another card's payment.
    await self.x_row(session, seeded)
    assert (await self.refresh(session, seeded, card))["decision"] is None

  async def test_a_card_check_that_cannot_be_read_leaves_the_card_out_never_the_check(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reader.answer = RECEIPT_READING
    receipt = await self.x_receipt(session, seeded)
    tx = await self.x_row(session, seeded)
    fetch_fails_on(monkeypatch, "FROM cash_accounts")
    assert (await self.refresh(session, seeded, receipt))["decision"] == decision(tx, "rule_amount_date", "trolig")


class TestRefreshReadsAndRates:
  async def test_a_document_the_matcher_does_not_pay_gets_an_empty_answer_and_no_bank_read(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reader.answer = reading({"document_type": "government_letter", "amount_due_for_payment": 1250})
    item_id = await item(session, seeded)
    log = fetch_log(monkeypatch)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates)) == {"status": "updated", "decision": None}
    assert not any("FROM transactions" in sql for sql in log)

  @HEAD_GIRO_PASS
  async def test_reads_the_supplier_card_for_its_giro_and_name(self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates) -> None:
    reader.answer = reading(
      {
        "document_type": "supplier_invoice",
        "seller_name": "Okänd",
        "amount_due_for_payment": 1250,
        "invoice_issue_date": "2026-09-01",
        "payment_due_date": "2026-09-30",
      }
    )
    supplier = (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name, bankgiro) VALUES (:c, :u, 'Kontorsbolaget AB', '999-0003') RETURNING id"),
        {"c": seeded.company_id, "u": seeded.user_id},
      )
    ).scalar_one()
    item_id = await item(session, seeded, matched_supplier_id=supplier)
    tx = await bank_row(session, seeded, reference=None, counterparty_account="999-0003")
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates))
    assert outcome == {"status": "updated", "decision": decision(tx, "rule_counterparty", "stark")}

  async def test_a_foreign_document_asks_riksbanken_for_its_kronor_value_on_the_issue_date(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    reader.answer = reading(
      {
        "document_type": "receipt",
        "seller_name": "OpenAI, LLC",
        "amount_due_for_payment": 20,
        "invoice_currency_code": "USD",
        "invoice_issue_date": "2026-09-10",
      }
    )
    item_id = await item(session, seeded)
    await bank_row(session, seeded, amount=-215, reference=None, merchant_name="OPENAI", date=date(2026, 9, 11))
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates))
    assert rates.calls == [("USD", "2026-09-10")]
    assert outcome["decision"] is not None
    assert (outcome["decision"]["evidence_level"], outcome["decision"]["basis"]) == ("trolig", "rule_amount_date")

  async def test_a_document_in_a_currency_riksbanken_has_no_rate_for_is_checked_without_a_kronor_value_no_proposal_no_request_no_error(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reader.answer = reading(
      {
        "document_type": "receipt",
        "seller_name": "Hotel Vlora",
        "amount_due_for_payment": 7000,
        "invoice_currency_code": "ALL",
        "invoice_issue_date": "2026-08-23",
      }
    )
    requests: list[str] = []

    async def no_request(url: str) -> Any:
      requests.append(url)
      raise AssertionError("no request")

    monkeypatch.setattr(riksbanken, "_riksbanken_fetch", no_request)
    item_id = await item(session, seeded)
    await bank_row(session, seeded, amount=-700, reference=None, merchant_name="HOTEL VLORA", date=date(2026, 8, 23))
    # The default rate lookup (Riksbanken through fetch_exchange_rate), not an injected one.
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, BankMatchRefreshDeps(today="2026-10-16"))
    assert outcome == {"status": "updated", "decision": None}
    assert requests == []

  async def test_throws_on_a_failed_read_leaving_the_stored_answer_as_it_was(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    item_id = await item(session, seeded)
    fetch_fails_on(monkeypatch, "FROM invoice_inbox_items")
    with pytest.raises(RuntimeError, match="boom"):
      await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, deps(rates))
    assert (await item_row(session, item_id))["bank_match_checked_at"] is None


def giro_reading(issue: str, due: str) -> dict[str, Any]:
  return reading(
    {
      "document_type": "supplier_invoice",
      "seller_name": "Kontorsbolaget AB",
      "amount_due_for_payment": 1250,
      "invoice_currency_code": "SEK",
      "payment_account_bankgiro": "999-0003",
      "invoice_issue_date": issue,
      "payment_due_date": due,
    }
  )


SEPTEMBER = giro_reading("2026-09-01", "2026-09-30")
OCTOBER = giro_reading("2026-10-01", "2026-10-31")
OCTOBER_READ = {**READ, "invoice": {**READ["invoice"], "invoiceDate": "2026-10-01", "dueDate": "2026-10-31", "paymentReference": None}}
LATE_TODAY = BankMatchRefreshDeps(today="2026-10-28")


class TestALatePaymentAndTheOtherOpenItems:
  """The same amount to the same giro every month: September's invoice and October's. The row was paid on 2026-10-25:
  inside October's window, 25 days after September's due date."""

  @pytest.fixture
  def months(self, reader: Reader) -> Callable[[str, str | None], None]:
    def bind(september: str, october: str | None = None) -> None:
      reader.answer = SEPTEMBER
      if october:
        reader.by_item[october] = OCTOBER

    return bind

  async def september(self, session: AsyncSession, seeded: Seeded) -> str:
    return await item(session, seeded)

  async def october(self, session: AsyncSession, seeded: Seeded, **over: Any) -> str:
    return await item(session, seeded, **{"created_at": datetime(2026, 10, 2, 8, tzinfo=UTC), "extracted_data": OCTOBER_READ, **over})

  async def paid(self, session: AsyncSession, seeded: Seeded) -> str:
    return await bank_row(session, seeded, date=date(2026, 10, 25), reference=None, counterparty_account="999-0003")

  @HEAD_GIRO_PASS
  async def test_late_and_alone_the_payee_giro_proposes_it_stark(self, session: AsyncSession, seeded: Seeded, months: Any) -> None:
    september = await self.september(session, seeded)
    months(september)
    tx = await self.paid(session, seeded)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, september, RULES, LATE_TODAY) == {
      "status": "updated",
      "decision": decision(tx, "rule_counterparty", "stark"),
    }

  @HEAD_GIRO_PASS
  async def test_this_months_item_read_as_it_reads_itself_holds_the_row_last_months_late_claim_gives_it_up(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september, october)
    await self.paid(session, seeded)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, september, RULES, LATE_TODAY) == {"status": "updated", "decision": None}
    # The rival was read through the same reading as the item itself.
    assert reader.calls == [september, october]

  @HEAD_GIRO_PASS
  async def test_rivals_are_read_only_when_a_late_claim_could_be_proposed(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september, october)
    on_time = await bank_row(session, seeded, date=date(2026, 9, 28), reference=None, counterparty_account="999-0003")
    await self.paid(session, seeded)
    log = fetch_log(monkeypatch)
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, september, RULES, LATE_TODAY)
    assert outcome["decision"] is not None and outcome["decision"]["transaction_id"] == on_time
    assert reader.calls == [september]
    # No read of the open queue.
    assert not any(OPEN_QUEUE in sql for sql in log)

  async def test_more_open_items_with_the_amount_than_can_be_weighed_no_late_claim(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader
  ) -> None:
    september = await self.september(session, seeded)
    months(september)
    for _ in range(RIVALS_READ + 1):
      await self.october(session, seeded)
    await self.paid(session, seeded)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, september, RULES, LATE_TODAY) == {"status": "updated", "decision": None}
    assert reader.calls == [september]

  async def test_a_rival_that_cannot_be_read_no_late_claim_and_the_check_itself_still_answers(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september)
    reader.by_item[october] = RuntimeError("unreadable")
    await self.paid(session, seeded)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, september, RULES, LATE_TODAY) == {"status": "updated", "decision": None}

  @HEAD_GIRO_PASS
  async def test_an_item_that_arrives_later_and_holds_a_row_better_the_other_items_standing_late_claim_is_looked_at_again_once(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september, october)
    tx = await self.paid(session, seeded)
    # September proposed the row while October was not yet in the inbox.
    september_key = await check_key_of(session, september)
    await stamp(
      session,
      september,
      bank_match_transaction_id=UUID(tx),
      bank_match_basis="rule_counterparty",
      bank_match_evidence_level="stark",
      bank_match_checked_at=datetime(2026, 10, 26, 8, tzinfo=UTC),
      bank_match_source_key=september_key,
    )
    log = fetch_log(monkeypatch)
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, october, RULES, LATE_TODAY) == {
      "status": "updated",
      "decision": decision(tx, "rule_counterparty", "stark"),
      "others": {"checked": 1, "failed": 0},
    }
    # October's answer, then September's withdrawn: the row is October's.
    assert str((await item_row(session, october))["bank_match_transaction_id"]) == tx
    withdrawn = await item_row(session, september)
    assert (withdrawn["bank_match_transaction_id"], withdrawn["bank_match_source_key"]) == (None, september_key)
    assert withdrawn["bank_match_checked_at"] > datetime(2026, 10, 26, 8, tzinfo=UTC)
    # September's look goes no further: one ask for others in all.
    assert sum(1 for sql in log if OTHERS_ASKED in sql) == 1

  @HEAD_GIRO_PASS
  async def test_nothing_to_look_at_again_when_the_answer_stands_or_the_item_could_claim_no_row(
    self, session: AsyncSession, seeded: Seeded, months: Any, reader: Reader, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september, october)
    tx = await self.paid(session, seeded)
    standing = {
      "bank_match_transaction_id": UUID(tx),
      "bank_match_basis": "rule_counterparty",
      "bank_match_evidence_level": "stark",
      "bank_match_checked_at": datetime(2026, 10, 26, 8, tzinfo=UTC),
    }
    await stamp(session, october, **standing, bank_match_source_key=await check_key_of(session, october))
    await stamp(session, september, **standing, bank_match_source_key=await check_key_of(session, september))
    log = fetch_log(monkeypatch)
    assert (await refresh_inbox_item_bank_match(session, seeded.company_id, october, RULES, LATE_TODAY))["status"] == "unchanged"
    assert not any(OTHERS_ASKED in sql for sql in log)

    elsewhere = await seed(session, name="Utan rad AB")
    lone_october = await self.october(session, elsewhere)
    reader.by_item[lone_october] = OCTOBER
    assert await refresh_inbox_item_bank_match(session, elsewhere.company_id, lone_october, RULES, LATE_TODAY) == {"status": "updated", "decision": None}
    assert not any(OTHERS_ASKED in sql for sql in log)

  @HEAD_GIRO_PASS
  async def test_a_look_at_the_others_that_fails_is_counted_never_thrown_the_items_own_answer_is_written(
    self, session: AsyncSession, seeded: Seeded, months: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    october = await self.october(session, seeded)
    months("none", october)
    tx = await self.paid(session, seeded)
    fetch_fails_on(monkeypatch, OTHERS_ASKED)
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, october, RULES, LATE_TODAY)
    assert outcome == {"status": "updated", "decision": decision(tx, "rule_counterparty", "stark"), "others": {"checked": 0, "failed": 1}}
    assert str((await item_row(session, october))["bank_match_transaction_id"]) == tx

  @HEAD_GIRO_PASS
  async def test_without_recheck_others_the_check_looks_no_further(
    self, session: AsyncSession, seeded: Seeded, months: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    october = await self.october(session, seeded)
    months("none", october)
    tx = await self.paid(session, seeded)
    log = fetch_log(monkeypatch)
    outcome = await refresh_inbox_item_bank_match(session, seeded.company_id, october, RULES, BankMatchRefreshDeps(today="2026-10-28", recheck_others=False))
    assert outcome == {"status": "updated", "decision": decision(tx, "rule_counterparty", "stark")}
    assert not any(OTHERS_ASKED in sql for sql in log)

  async def test_a_bank_arrival_reads_the_open_queue_once_each_check_weighs_its_rivals_from_it_and_looks_no_further(
    self, session: AsyncSession, seeded: Seeded, months: Any, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    september, october = await self.september(session, seeded), await self.october(session, seeded)
    months(september, october)
    tx = await self.paid(session, seeded)
    arrived = [{"id": tx, "company_id": str(seeded.company_id), "amount": -1250, "currency": "SEK", "journal_entry_id": None, "is_ignored": False}]
    log = fetch_log(monkeypatch)
    assert await refresh_inbox_bank_matches_for_transactions(session, seeded.company_id, arrived, RULES, LATE_TODAY) == {"items_checked": 2, "failed": 0}
    # One read of the open queue, none of the others' proposals.
    assert sum(1 for sql in log if OPEN_QUEUE in sql and f"LIMIT {OPEN_ITEMS_SCANNED}" in sql) == 1
    assert not any(OTHERS_ASKED in sql for sql in log)


def peppol_reading(*, due_date: str, total: int = 1250, reference: str | None = None) -> dict[str, Any]:
  """An agent's reading of peppol_invoice_json() in place of the delivery's (gnubok_set_inbox_extracted_data marks it
  with AGENT_READING_CONFIDENCE; without the marker the difference would be a person's correction, which outranks the
  UBL): the UBL still says 1250 kr, OCR 1234567897, due 2026-10-31."""
  extraction = json.loads(js_stringify(to_js_value(peppol_reader.to_extraction(peppol_reader.parse(peppol_invoice_json())))))
  return {
    **extraction,
    "confidence": AGENT_READING_CONFIDENCE,
    "invoice": {**extraction["invoice"], "dueDate": due_date, "paymentReference": reference},
    "totals": {**extraction["totals"], "total": total},
  }


class TestAPeppolItemIsReadFromItsUbl:
  """Not in the TS file, which mocks the reading: the bound rules carry the Peppol reader, so the archived UBL outranks
  an agent's reading stored on the item, for the item checked and for the rivals it is weighed against. The real reading runs."""

  @pytest.fixture(autouse=True)
  def seller_country(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_seller_country(monkeypatch)

  async def peppol_item(self, session: AsyncSession, seeded: Seeded, extracted: dict[str, Any]) -> str:
    context = {"channel": "peppol", "peppol_provider": "qvalia", "peppol_document_id": "pd-1"}
    item_id = await item(session, seeded, source="peppol", extracted_data=extracted, created_at=datetime(2026, 10, 2, 8, tzinfo=UTC))
    await session.execute(
      text("UPDATE invoice_inbox_items SET channel_context = CAST(:x AS jsonb) WHERE id = :i"), {"x": json.dumps(context), "i": UUID(item_id)}
    )
    await insert_peppol(session, seeded, provider_document_id="pd-1", inbox_item_id=UUID(item_id), ubl=peppol_invoice_json())
    return item_id

  async def test_the_match_uses_the_ubls_amount_and_ocr_not_an_agents_reading(self, session: AsyncSession, seeded: Seeded) -> None:
    item_id = await self.peppol_item(session, seeded, peppol_reading(total=999, reference="4711000123", due_date="2026-09-30"))
    paid = await bank_row(session, seeded, amount=-1250, date=date(2026, 10, 30), reference="1234567897")
    stored = await bank_row(session, seeded, amount=-999, date=date(2026, 9, 30), reference="4711000123")
    today = BankMatchRefreshDeps(today="2026-11-02")
    # Without the reader the agent's reading names the other row.
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, RULES, today) == {
      "status": "updated",
      "decision": decision(stored, "rule_ocr_reference", "exakt"),
    }
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, item_id, INBOX_BANK_MATCH_RULES, today) == {
      "status": "updated",
      "decision": decision(paid, "rule_ocr_reference", "exakt"),
    }

  async def test_a_peppol_rival_holds_the_row_by_its_ubls_due_date(self, session: AsyncSession, seeded: Seeded) -> None:
    late = await item(session, seeded, extracted_data=peppol_reading(due_date="2026-09-30"))
    # Its stored reading says August, later still; its UBL says 2026-10-31, and the row is then paid on time.
    await self.peppol_item(session, seeded, peppol_reading(due_date="2026-08-31"))
    seller = "Exempel Leverantör AB"
    tx = await bank_row(session, seeded, date=date(2026, 10, 28), reference=None, description=seller, original_description=seller, merchant_name=seller)
    today = BankMatchRefreshDeps(today="2026-10-29")
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, late, RULES, today) == {
      "status": "updated",
      "decision": decision(tx, "rule_amount_date", "trolig"),
    }
    assert await refresh_inbox_item_bank_match(session, seeded.company_id, late, INBOX_BANK_MATCH_RULES, today) == {"status": "updated", "decision": None}


class TestInboxBankMatchRules:
  async def test_binds_the_bank_feeds_own_matchers_not_copies(self) -> None:
    assert (
      BankMatchRefreshRules(
        match_supplier_invoice=find_supplier_invoice_match,
        counterparty_giro_digits=counterparty_giro_digits,
        giro_key=giro_key,
        peppol_reader=peppol_reader,
      )
      == INBOX_BANK_MATCH_RULES
    )


class TestMayBePaidBy:
  def test_the_same_amount_in_the_same_currency_whatever_the_sign(self) -> None:
    assert may_be_paid_by(READ, [{"id": "a", "amount": -1250, "currency": "SEK"}]) is True
    assert may_be_paid_by(READ, [{"id": "a", "amount": -1251, "currency": "SEK"}]) is False

  def test_another_currency_a_row_that_names_the_supplier(self) -> None:
    assert may_be_paid_by(READ, [{"id": "a", "amount": -110, "currency": "EUR", "merchant_name": "KONTORSBOLAGET"}]) is True
    assert may_be_paid_by(READ, [{"id": "a", "amount": -110, "currency": "EUR", "merchant_name": "IKEA"}]) is False

  def test_nothing_without_a_total(self) -> None:
    assert may_be_paid_by({**READ, "totals": {}}, [{"id": "a", "amount": -1250, "currency": "SEK"}]) is False
    assert may_be_paid_by(None, [{"id": "a", "amount": -1250, "currency": "SEK"}]) is False


class TestRefreshInboxBankMatchesForTransactions:
  @staticmethod
  def arrived(company: Any, **over: Any) -> dict[str, Any]:
    return {"id": "tx-1", "company_id": str(company), "amount": -1250, "currency": "SEK", "journal_entry_id": None, "is_ignored": False, **over}

  async def test_looks_again_only_at_the_open_items_a_new_row_could_pay(self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates) -> None:
    payable = await item(session, seeded)
    other_amount = await item(session, seeded, extracted_data={**READ, "totals": {"total": 99}})
    archived = await item(session, seeded, routed_to_arkiv_at=datetime(2026, 9, 3, 10, tzinfo=UTC))
    elsewhere = await seed(session, name="Annat AB")
    foreign = await item(session, elsewhere)
    await bank_row(session, seeded)
    result = await refresh_inbox_bank_matches_for_transactions(session, seeded.company_id, [self.arrived(seeded.company_id)], RULES, deps(rates))
    assert result == {"items_checked": 1, "failed": 0}
    assert reader.calls == [payable]
    for untouched in (other_amount, archived, foreign):
      assert (await item_row(session, untouched))["bank_match_checked_at"] is None

  async def test_skips_booked_ignored_and_other_companies_rows_without_reading_the_inbox(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    log = fetch_log(monkeypatch)
    rows_in = [
      self.arrived(seeded.company_id, journal_entry_id="je-1"),
      self.arrived(seeded.company_id, id="tx-2", is_ignored=True),
      self.arrived(seeded.company_id, id="tx-3", company_id="company-2"),
      self.arrived(seeded.company_id, id="tx-4", amount=0),
    ]
    assert await refresh_inbox_bank_matches_for_transactions(session, seeded.company_id, rows_in, RULES, deps(rates)) == {"items_checked": 0, "failed": 0}
    assert log == []

  async def test_caps_the_items_looked_at_per_arrival_and_one_failing_item_does_not_stop_the_rest(
    self, session: AsyncSession, seeded: Seeded, reader: Reader, rates: Rates
  ) -> None:
    for _ in range(ITEMS_REFRESHED_PER_ARRIVAL + 5):
      await item(session, seeded)
    reader.fail_once = True
    assert await refresh_inbox_bank_matches_for_transactions(session, seeded.company_id, [self.arrived(seeded.company_id)], RULES, deps(rates)) == {
      "items_checked": ITEMS_REFRESHED_PER_ARRIVAL,
      "failed": 1,
    }
