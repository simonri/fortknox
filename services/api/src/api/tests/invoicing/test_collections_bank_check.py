"""Port of src/lib/collections/__tests__/bank-check.test.ts. The rows are transactions read through open_bank_rows; which shapes the
view leaves out is tests/banking/test_pg_bank_row_open_read.py."""

from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices.collections_bank_check import bank_check_outcome, bank_check_snapshot, bank_freshness, classify_bank_candidates, run_bank_check
from api.invoices.ocr_keys import invoice_reference_keys
from api.models.user import User
from api.tests.fixtures.pg import insert_cash_account, insert_transaction
from api.tests.invoicing.collections_world import seed_bank
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NUMBER = "20261042"
KEYS = {k.form: k.key for k in invoice_reference_keys(NUMBER)}
OCR = KEYS["ocr"]


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "tx-1",
    "date": "2026-09-15",
    "amount": Decimal(500),
    "description": "Insättning",
    "original_description": None,
    "merchant_name": None,
    "reference": None,
    "potential_invoice_id": None,
    **overrides,
  }


def classify(*rows: dict[str, Any], dismissed: Sequence[str] = ()) -> list[dict[str, Any]]:
  return classify_bank_candidates(
    rows,
    invoice={"id": "inv-1", "invoice_number": NUMBER},
    customer_name="Kundbolaget Norr AB",
    remaining=Decimal(1250),
    dismissed_transaction_ids=dismissed,
  )


def reasons(*rows: dict[str, Any]) -> list[str]:
  return [c["reason"] for c in classify(*rows)]


class TestClassifyBankCandidates:
  def test_finds_the_printed_ocr_in_the_reference_whatever_the_amount(self) -> None:
    [candidate] = classify(row(reference=OCR, amount=Decimal(99999)))
    assert (candidate["transactionId"], candidate["reason"], candidate["dismissed"]) == ("tx-1", "reference", False)

  def test_finds_bankgirots_length_digit_ocr_in_the_reference_and_as_a_whole_number_in_the_free_text(self) -> None:
    with_length = KEYS["ocr_length"]
    assert reasons(row(reference=with_length, amount=Decimal(99999))) == ["reference"]
    assert reasons(row(description=f"Betalning {with_length}", amount=Decimal(99999))) == ["reference"]
    assert reasons(row(description=f"Betalning 9{with_length}", amount=Decimal(99999))) == []

  def test_finds_the_invoice_number_in_the_free_text(self) -> None:
    assert reasons(row(description="Betalning faktura 20261042")) == ["reference"]

  @pytest.mark.parametrize(("amount", "found"), [("300", ["name"]), ("1251", ["name"]), ("1251.01", [])])
  def test_finds_the_customer_name_with_an_amount_up_to_what_is_left(self, amount: str, found: list[str]) -> None:
    assert reasons(row(description="KUNDBOLAGET NORR", amount=Decimal(amount))) == found

  def test_takes_the_matcher_hint_for_this_invoice(self) -> None:
    assert reasons(row(potential_invoice_id="inv-1")) == ["hint"]

  def test_ignores_outgoing_rows_and_unrelated_payments(self) -> None:
    assert classify(row(amount=Decimal(-500), reference=OCR), row(id="tx-2", description="Lön")) == []

  def test_lists_a_dismissed_candidate_without_letting_it_block(self) -> None:
    candidates = classify(row(reference=OCR), dismissed=["tx-1"])
    assert [c["dismissed"] for c in candidates] == [True]
    assert bank_check_outcome("fresh", candidates) == "pass"

  def test_lists_the_newest_first(self) -> None:
    rows = [row(id=f"tx-{day}", date=f"2026-09-{day}", reference=OCR) for day in ("10", "20", "15")]
    assert [c["transactionId"] for c in classify(*rows)] == ["tx-20", "tx-15", "tx-10"]


class TestFreshnessAndOutcome:
  @staticmethod
  def account(*, fresh: bool, connected: bool = True) -> dict[str, Any]:
    return {"cashAccountId": "ca", "bankConnectionId": "bc" if connected else None, "syncedAt": "2026-10-06T08:00:00+00:00", "fresh": fresh}

  def test_answers_no_bank_without_a_connected_payee_account_and_stale_when_one_is_not_fresh(self) -> None:
    assert bank_freshness([]) == "no_bank"
    assert bank_freshness([self.account(fresh=True, connected=False)]) == "no_bank"
    assert bank_freshness([self.account(fresh=False)]) == "stale"
    assert bank_freshness([self.account(fresh=True)]) == "fresh"

  def test_puts_candidates_before_freshness(self) -> None:
    assert bank_check_outcome("stale", classify(row(reference=OCR))) == "candidates"
    assert bank_check_outcome("stale", []) == "stale"
    assert bank_check_outcome("no_bank", []) == "no_bank"


SYNCED = datetime(2026, 10, 6, 2, tzinfo=UTC)
NOW = datetime(2026, 10, 6, 10, tzinfo=UTC)


@pytest.mark.asyncio
class TestRunBankCheck:
  @pytest_asyncio.fixture(autouse=True)
  async def _world(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user.id
    self.cash, self.bank = await seed_bank(session, company, user.id, SYNCED)

  async def check(self, *, account: str | None = None, dismissed: Sequence[str] = ()) -> dict[str, Any]:
    return await run_bank_check(
      self.session,
      self.company,
      invoice={
        "id": str(uuid4()),
        "invoice_number": NUMBER,
        "invoice_date": "2026-08-01",
        "currency": "SEK",
        "payment_cash_account_id": account,
      },
      customer_name="Kundbolaget Norr AB",
      remaining=Decimal(1250),
      dismissed_transaction_ids=dismissed,
      today="2026-10-06",
      now=NOW,
    )

  async def tx(self, *, day: date = date(2026, 9, 15), amount: int = 1250, description: str = "Insättning", **values: Any) -> str:
    tx_id = await insert_transaction(self.session, self.company, self.user, amount=amount, transaction_date=day, description=description)
    if values:
      sets = ", ".join(f"{k} = :{k}" for k in values)
      await self.session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id"), {"id": tx_id, **values})
    return str(tx_id)

  async def test_passes_with_a_fresh_payee_account_and_no_unexplained_payment(self) -> None:
    result = await self.check()
    assert (result["outcome"], result["freshness"], result["candidates"], result["checkedAt"]) == ("pass", "fresh", [], "2026-10-06T10:00:00.000Z")
    assert result["lastSyncedAt"] == "2026-10-06T02:00:00+00:00"
    [account] = result["payeeAccounts"]
    assert (account["cashAccountId"], account["ledgerAccount"], account["bankConnectionId"], account["fresh"]) == (self.cash, "1930", self.bank, True)

  @pytest.mark.parametrize(
    ("synced_at", "status", "outcome"),
    [
      (datetime(2026, 10, 5, 9, 59, tzinfo=UTC), "active", "stale"),
      (datetime(2026, 10, 5, 10, tzinfo=UTC), "active", "pass"),
      (SYNCED, "expired", "stale"),
      (None, "active", "stale"),
    ],
  )
  async def test_is_stale_when_the_account_was_not_synced_in_24_hours_or_its_connection_is_not_active(
    self, synced_at: datetime | None, status: str, outcome: str
  ) -> None:
    await self.session.execute(
      text("UPDATE bank_connections SET last_synced_at = :at, status = :s WHERE id = CAST(:b AS uuid)"), {"at": synced_at, "s": status, "b": self.bank}
    )
    assert (await self.check())["outcome"] == outcome

  async def test_reads_the_invoices_own_payee_account_before_the_currency_default(self) -> None:
    other = await insert_cash_account(self.session, self.company, "1940")
    result = await self.check(account=str(other))
    assert result["outcome"] == "no_bank"
    assert [(a["ledgerAccount"], a["bankConnectionId"]) for a in result["payeeAccounts"]] == [("1940", None)]

  async def test_reads_inbound_unexplained_rows_from_the_invoice_date_unclassified_rows_included(self) -> None:
    other_invoice = await insert_invoice(self.session, self.company, self.user, status="sent", invoice_number="9")
    hit = await self.tx(reference=OCR)
    unclassified = await self.tx(description="KUNDBOLAGET NORR", amount=400)
    await self.tx(reference=OCR, day=date(2026, 7, 31))
    await self.tx(reference=OCR, day=date(2026, 10, 7))
    await self.tx(reference=OCR, invoice_id=other_invoice)
    await self.tx(reference=OCR, is_business=False)
    await self.tx(reference=OCR, is_ignored=True)
    allocated = await self.tx(reference=OCR)
    await self.session.execute(
      text("""
        INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, transaction_id)
        VALUES (:u, :c, :i, '2026-09-15', 1250, 'SEK', CAST(:t AS uuid))
      """),
      {"u": self.user, "c": self.company, "i": other_invoice, "t": allocated},
    )
    result = await self.check()
    assert result["outcome"] == "candidates"
    assert {c["transactionId"] for c in result["candidates"]} == {hit, unclassified}

  async def test_reads_every_unexplained_row_so_an_early_payment_behind_a_long_backlog_is_still_found(self) -> None:
    await self.session.execute(
      text("""
        INSERT INTO transactions (company_id, user_id, currency, amount, date, description, is_ignored, category)
        SELECT :c, :u, 'SEK', 99, '2026-10-01', 'Swish ' || n, false, 'uncategorized' FROM generate_series(1, 1200) n
      """),
      {"c": self.company, "u": self.user},
    )
    early = await self.tx(day=date(2026, 8, 31), reference=OCR)
    result = await self.check()
    assert result["outcome"] == "candidates"
    assert [c["transactionId"] for c in result["candidates"]] == [early]

  async def test_stores_a_snapshot_with_the_attestation_and_the_dismissals(self) -> None:
    await self.session.execute(text("UPDATE bank_connections SET last_synced_at = '2026-10-05T01:00:00Z' WHERE id = CAST(:b AS uuid)"), {"b": self.bank})
    hit = await self.tx(reference=OCR)
    result = await self.check(dismissed=[hit])
    assert result["outcome"] == "stale"
    snapshot = bank_check_snapshot(
      result, actor_user_id="user-1", bank_attested=True, delivered_outcome="delivered", imported_attestation=False, response_attestation=False
    )
    at = "2026-10-06T10:00:00.000Z"
    assert snapshot == {
      "checked_at": at,
      "outcome": "stale",
      "payee_accounts": [{"cash_account_id": self.cash, "synced_at": "2026-10-05T01:00:00+00:00"}],
      "candidate_transaction_ids": [hit],
      "dismissed": [{"transaction_id": hit, "by": "user-1", "at": at}],
      "attested_by": "user-1",
      "attested_at": at,
      "delivered_outcome": "delivered",
      "imported_attestation": False,
      "response_attestation": False,
    }
