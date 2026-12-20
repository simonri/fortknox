"""src/lib/documents/inbox-bank-match.ts: the stored proposal and its read (ported early by documents.delta.02 for
getInboxItem's bank_match), and below the port of its test file. The source key and the rule bases are pinned to the
TS by tests/parity/documents/test_parity_bank_match.py; the reads run on real rows.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents import repository
from api.documents.inbox_bank_match import (
  BANK_MATCH_RULES_VERSION,
  BankMatchSchema,
  BankRowSearch,
  bank_match_check_key,
  bank_match_link_evidence,
  bank_match_rules_of,
  bank_match_source_key,
  read_inbox_bank_match,
  read_inbox_bank_matches,
  search_proposable_bank_rows,
  stored_bank_match,
)
from api.documents.inbox_item_state import INBOX_ITEM_DOCUMENT_HOLD, with_document_hold
from api.tests.banking.conftest import replica
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.documents.test_document_actions import insert_item
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

READING = {"supplier": {"name": "ICA Maxi"}, "totals": {"total": 125}, "invoice": {"currency": "SEK"}}


class TestRulesVersion:
  def test_the_rules_version_rides_on_the_stored_key(self) -> None:
    key = bank_match_check_key({"id": "x", "extracted_data": READING})
    assert key.endswith("-r2")
    assert (bank_match_rules_of(key), bank_match_rules_of("v1:abcdef01"), bank_match_rules_of(""), bank_match_rules_of(None)) == (2, 1, None, None)


@pytest.mark.asyncio
class TestReadInboxBankMatch:
  async def proposed(self, session: AsyncSession, seeded: Seeded, tx: UUID, **over: Any) -> dict[str, Any]:
    """An open item carrying a proposal for `tx`, made for the reading it has, as the getInboxItem read gives it."""
    item = await insert_item(session, seeded, extracted_data=READING)
    key = bank_match_check_key({"id": str(item), "extracted_data": READING})
    await session.execute(
      text("""
        UPDATE invoice_inbox_items SET bank_match_transaction_id = :t, bank_match_basis = 'rule_amount_date',
               bank_match_evidence_level = 'stark', bank_match_source_key = :k WHERE id = :i
      """),
      {"t": tx, "k": key, "i": item},
    )
    for column, value in over.items():
      await session.execute(text(f"UPDATE invoice_inbox_items SET {column} = :v WHERE id = :i"), {"v": value, "i": item})
    found = await row(session, f"SELECT *, {INBOX_ITEM_DOCUMENT_HOLD} FROM invoice_inbox_items WHERE id = :i", i=item)
    assert found is not None
    return with_document_hold(found)

  async def test_answers_the_proposal_while_the_item_is_open_reads_the_same_and_its_bank_row_is_free(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    item = await self.proposed(session, seeded, tx)
    match = await read_inbox_bank_match(session, seeded.company_id, item)
    assert match is not None
    assert (match["transaction_id"], match["currency"], match["basis"], match["evidence_level"]) == (str(tx), "SEK", "rule_amount_date", "stark")
    assert float(match["amount"]) == -125
    assert await read_inbox_bank_matches(session, seeded.company_id, [item]) == {str(item["id"]): match}

  async def test_answers_none_once_the_item_is_no_longer_open_or_reads_otherwise(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    routed = await self.proposed(session, seeded, tx, routed_to_arkiv_at=datetime(2026, 3, 1, 10, tzinfo=UTC))
    assert await read_inbox_bank_match(session, seeded.company_id, routed) is None
    edited = await self.proposed(session, seeded, tx)
    edited["extracted_data"] = {**READING, "totals": {"total": 130}}
    assert await read_inbox_bank_match(session, seeded.company_id, edited) is None

  async def test_answers_none_for_a_bank_row_booked_or_claimed_by_another_item(self, session: AsyncSession, seeded: Seeded) -> None:
    booked = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    entry = await insert_posted_journal_entry(session, seeded, voucher_number=1)
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :t"), {"je": entry, "t": booked})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    assert await read_inbox_bank_match(session, seeded.company_id, await self.proposed(session, seeded, booked)) is None

    claimed = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    item = await self.proposed(session, seeded, claimed)
    await insert_item(session, seeded, matched_transaction_id=claimed)
    assert await read_inbox_bank_match(session, seeded.company_id, item) is None

  async def test_a_document_on_the_bank_row_must_be_the_items_own(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=-125)
    other = await insert_doc(session, seeded)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": other, "t": tx})
    assert await read_inbox_bank_match(session, seeded.company_id, await self.proposed(session, seeded, tx)) is None


# Port of src/lib/documents/__tests__/inbox-bank-match.test.ts (33 cases). The pure cases run on item dicts as the TS
# does; the reads run on real rows (the TS queued PostgREST answers per table): a column the TS row carried pointing at
# a verifikat or invoice the case does not build is written with FK enforcement off (`replica`), and a read asserted
# on its filters is shown by a row outside them.

COMPANY = "company-1"

READ = {
  "supplier": {"name": "Kontorsbolaget AB", "bankgiro": "999-0003", "plusgiro": None},
  "invoice": {"invoiceDate": "2026-09-01", "dueDate": "2026-09-30", "currency": "SEK", "paymentReference": "4711000123"},
  "totals": {"total": 1250, "subtotal": 1000, "vatAmount": 250},
  "documentKind": "supplier_invoice",
}


def ts_item(**overrides: Any) -> dict[str, Any]:
  base: dict[str, Any] = {
    "id": "item-1",
    "document_id": "doc-1",
    "extracted_data": READ,
    "kind_hint": None,
    "matched_supplier_id": None,
    "matched_transaction_id": None,
    "created_supplier_invoice_id": None,
    "created_journal_entry_id": None,
    "routed_to_arkiv_at": None,
    "bank_match_transaction_id": "tx-1",
    "bank_match_basis": "rule_ocr_reference",
    "bank_match_evidence_level": "exakt",
    **{k: v for k, v in overrides.items() if k != "bank_match_source_key"},
  }
  return {**base, "bank_match_source_key": overrides.get("bank_match_source_key") or bank_match_source_key(base)}


BANK_ROW = {
  "date": date(2026, 9, 25),
  "amount": -1250,
  "currency": "SEK",
  "description": "Betalning OCR",
  "original_description": "Betalning OCR",
  "merchant_name": "KONTORSBOLAGET",
  "reference": "4711000123",
}


async def bank_row(session: AsyncSession, seeded: Seeded, **overrides: Any) -> str:
  """A transactions row as the TS bankRow() reads; `voucher_links` books it into a samlingsverifikat."""
  links = overrides.pop("voucher_links", 0)
  columns = {**BANK_ROW, **overrides}
  tx = await insert_transaction(session, seeded.company_id, seeded.user_id, amount=columns.pop("amount"), transaction_date=columns.pop("date"))
  async with replica(session):
    sets = ", ".join(f"{k} = :{k}" for k in columns)
    await session.execute(text(f"UPDATE transactions SET {sets} WHERE id = :id"), {**columns, "id": tx})
    for _ in range(links):
      await session.execute(
        text(
          "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role) "
          + "VALUES (:u, :c, :t, :e, 1250, 'bank_line')"
        ),
        {"u": seeded.user_id, "c": seeded.company_id, "t": tx, "e": uuid4()},
      )
  return str(tx)


async def paid_by(session: AsyncSession, seeded: Seeded, table: str, tx: str, company_id: UUID | None = None) -> None:
  owner = "supplier_invoice_id" if table == "supplier_invoice_payments" else "invoice_id"
  async with replica(session):
    await session.execute(
      text(f"INSERT INTO {table} (user_id, company_id, {owner}, payment_date, amount, transaction_id) VALUES (:u, :c, :o, '2026-09-25', 1250, :t)"),
      {"u": seeded.user_id, "c": company_id or seeded.company_id, "o": uuid4(), "t": UUID(tx)},
    )


async def paired_item(session: AsyncSession, seeded: Seeded, tx: str) -> UUID:
  return await insert_item(session, seeded, matched_transaction_id=UUID(tx))


class FetchLog:
  """The SQL each repository.fetch ran: the TS asserted reads per table on its mock."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.sql: list[str] = []
    real = repository.fetch

    async def logged(session: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
      self.sql.append(sql)
      return await real(session, sql, params)

    monkeypatch.setattr(repository, "fetch", logged)

  def reads_of(self, table: str) -> int:
    return sum(1 for sql in self.sql if f"FROM {table} " in sql)


def failing_reads_of(monkeypatch: pytest.MonkeyPatch, table: str) -> None:
  real = repository.fetch

  async def fetch(session: AsyncSession, sql: str, params: Any = None) -> repository.Fetched:
    if f"FROM {table} " in sql:
      return repository.Fetched(rows=[], error={"message": "timeout"})
    return await real(session, sql, params)

  monkeypatch.setattr(repository, "fetch", fetch)


class TestBankMatchSourceKey:
  def test_is_the_same_for_the_same_reading_whatever_the_key_order(self) -> None:
    reordered = {
      "documentKind": "supplier_invoice",
      "totals": {"vatAmount": 250, "total": 1250, "subtotal": 1000},
      "invoice": READ["invoice"],
      "supplier": READ["supplier"],
    }
    assert bank_match_source_key(ts_item(extracted_data=reordered)) == bank_match_source_key(ts_item())

  def test_ignores_what_the_matcher_never_reads_a_purchase_category_the_lines(self) -> None:
    categorised = {**READ, "purchaseCategory": {"code": "expense.office.supplies", "source": "person"}, "lineItems": [{"description": "Papper"}]}
    assert bank_match_source_key(ts_item(extracted_data=categorised)) == bank_match_source_key(ts_item())

  def test_changes_with_the_amount_the_ocr_the_supplier_or_the_declared_kind(self) -> None:
    key = bank_match_source_key(ts_item())
    assert bank_match_source_key(ts_item(extracted_data={**READ, "totals": {**READ["totals"], "total": 1000}})) != key
    assert bank_match_source_key(ts_item(extracted_data={**READ, "invoice": {**READ["invoice"], "paymentReference": "1"}})) != key
    assert bank_match_source_key(ts_item(matched_supplier_id="supplier-2")) != key
    assert bank_match_source_key(ts_item(kind_hint="receipt")) != key


class TestBankMatchCheckKeyAndRulesOf:
  def test_a_check_stores_the_readings_fingerprint_and_the_rules_in_force(self) -> None:
    assert BANK_MATCH_RULES_VERSION == 2
    assert bank_match_check_key(ts_item()) == f"{bank_match_source_key(ts_item())}-r2"
    assert len(bank_match_check_key(ts_item())) <= 64
    assert bank_match_rules_of(bank_match_check_key(ts_item())) == 2

  def test_a_key_from_before_rules_carried_a_version_is_rules_1_no_key_is_none(self) -> None:
    assert bank_match_rules_of(bank_match_source_key(ts_item())) == 1
    assert bank_match_rules_of(None) is None
    assert bank_match_rules_of("") is None


class TestStoredBankMatch:
  def test_reads_the_proposal_of_an_open_item_that_still_reads_the_same(self) -> None:
    assert stored_bank_match(ts_item()) == {"transaction_id": "tx-1", "basis": "rule_ocr_reference", "evidence_level": "exakt"}

  def test_whichever_rules_wrote_it_an_older_answer_stands_until_the_item_is_looked_at_again(self) -> None:
    base = ts_item()
    assert stored_bank_match({**base, "bank_match_source_key": bank_match_check_key(base)}) == {
      "transaction_id": "tx-1",
      "basis": "rule_ocr_reference",
      "evidence_level": "exakt",
    }
    stored = stored_bank_match({**base, "bank_match_source_key": bank_match_source_key(base)})
    assert stored is not None and stored["transaction_id"] == "tx-1"

  def test_none_while_a_check_claimed_the_item_and_has_not_written_its_answer_the_claim_clears_the_key(self) -> None:
    assert stored_bank_match({**ts_item(), "bank_match_source_key": None}) is None

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"created_supplier_invoice_id": "si-1"}, id="converted to a supplier invoice"),
      pytest.param({"created_journal_entry_id": "je-1"}, id="booked"),
      pytest.param({"matched_transaction_id": "tx-9"}, id="paired with a bank row"),
      pytest.param({"routed_to_arkiv_at": "2026-09-03T10:00:00Z"}, id="moved to Arkiv"),
      pytest.param({"bank_match_transaction_id": None}, id="without a proposal"),
      pytest.param({"bank_match_basis": "user_confirmed"}, id="with a basis outside the vocabulary"),
      pytest.param({"bank_match_evidence_level": "ditt_val"}, id="with a level outside the vocabulary"),
      pytest.param({"bank_match_source_key": "v1:00000000"}, id="whose reading changed since"),
      pytest.param({"bank_match_source_key": "v1:00000000-r2"}, id="whose reading changed since, under the rules in force"),
    ],
  )
  def test_none_for_an_item(self, overrides: dict[str, Any]) -> None:
    assert stored_bank_match(ts_item(**overrides)) is None


class TestBankMatchLinkEvidence:
  def test_names_the_rule_when_the_booked_bank_row_is_the_proposed_one(self) -> None:
    assert bank_match_link_evidence(ts_item(), "tx-1") == {"rule_id": "inbox_bank_match:rule_ocr_reference"}

  def test_nothing_for_another_bank_row_or_without_a_proposal(self) -> None:
    assert bank_match_link_evidence(ts_item(), "tx-2") is None
    assert bank_match_link_evidence(ts_item(), None) is None
    assert bank_match_link_evidence(ts_item(bank_match_transaction_id=None), "tx-1") is None


@pytest.mark.asyncio
class TestReadInboxBankMatchAsTheTsReadsIt:
  async def test_answers_the_proposal_with_the_bank_row_as_it_stands(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await bank_row(session, seeded)
    match = await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=tx))
    assert match == {
      "transaction_id": tx,
      "date": "2026-09-25",
      "amount": -1250,
      "currency": "SEK",
      "counterparty": "KONTORSBOLAGET",
      "basis": "rule_ocr_reference",
      "evidence_level": "exakt",
    }
    BankMatchSchema.model_validate({**match, "transaction_id": "6f1d2b1e-4f9c-4b8e-9a3c-2f1d0e9c8b7a"})

  async def test_reads_nothing_for_an_item_without_a_standing_proposal(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    log = FetchLog(monkeypatch)
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(created_journal_entry_id="je-1")) is None
    assert log.sql == []

  @pytest.mark.parametrize(
    "overrides",
    [
      pytest.param({"journal_entry_id": uuid4()}, id="booked since"),
      pytest.param({"voucher_links": 1}, id="booked into a samlingsverifikat"),
      pytest.param({"is_ignored": True}, id="ignored"),
      pytest.param({"potential_supplier_invoice_id": uuid4()}, id="suggested for a registered supplier invoice by the bank feed"),
      pytest.param(
        {"potential_journal_entry_id": uuid4(), "potential_match_method": "reference", "potential_match_confidence": 0.9},
        id="matched to a verifikat by reconciliation",
      ),
      pytest.param({"document_id": uuid4()}, id="carrying another document"),
    ],
  )
  async def test_none_when_the_bank_row_is(self, session: AsyncSession, seeded: Seeded, overrides: dict[str, Any]) -> None:
    tx = await bank_row(session, seeded, **overrides)
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=tx)) is None

  async def test_keeps_the_proposal_when_the_row_carries_this_items_own_document(self, session: AsyncSession, seeded: Seeded) -> None:
    doc = uuid4()
    tx = await bank_row(session, seeded, document_id=doc)
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=tx, document_id=str(doc))) is not None

  @pytest.mark.parametrize("claim", ["supplier_invoice_payments", "invoice_payments", "invoice_inbox_items"])
  async def test_none_when_something_claims_the_bank_row(self, session: AsyncSession, seeded: Seeded, claim: str) -> None:
    tx = await bank_row(session, seeded)
    if claim == "invoice_inbox_items":
      await paired_item(session, seeded, tx)
    else:
      await paid_by(session, seeded, claim, tx)
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=tx)) is None

  async def test_none_when_the_bank_row_is_gone(self, session: AsyncSession, seeded: Seeded) -> None:
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=str(uuid4()))) is None

  async def test_throws_on_a_failed_read_for_the_caller_to_answer_null(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    failing_reads_of(monkeypatch, "transactions")
    with pytest.raises(RuntimeError, match="timeout"):
      await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=str(uuid4())))

  async def test_scopes_every_read_to_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await bank_row(session, seeded)
    other = await seed(session, name="Annat AB")
    # Another company's payment rows naming the row claim nothing here.
    await paid_by(session, seeded, "invoice_payments", tx, company_id=other.company_id)
    await paid_by(session, seeded, "supplier_invoice_payments", tx, company_id=other.company_id)
    assert await read_inbox_bank_match(session, seeded.company_id, ts_item(bank_match_transaction_id=tx)) is not None
    # And the row itself is not read for another company.
    assert await read_inbox_bank_match(session, other.company_id, ts_item(bank_match_transaction_id=tx)) is None


@pytest.mark.asyncio
class TestReadInboxBankMatchesAsTheTsReadsThem:
  @staticmethod
  def items(tx1: str, tx2: str, tx3: str, tx4: str) -> list[dict[str, Any]]:
    """Three open items with a proposal each, one closed, one without."""
    return [
      ts_item(id="item-1", bank_match_transaction_id=tx1),
      ts_item(id="item-2", document_id="doc-2", bank_match_transaction_id=tx2),
      ts_item(id="item-3", document_id="doc-3", bank_match_transaction_id=tx3),
      ts_item(id="booked", bank_match_transaction_id=tx4, created_journal_entry_id="je-1"),
      ts_item(id="none", bank_match_transaction_id=None),
    ]

  async def test_answers_every_standing_proposal_of_the_list_in_one_read_per_table_however_long_it_is(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx1, tx3, tx4 = await bank_row(session, seeded), await bank_row(session, seeded), await bank_row(session, seeded)
    tx2 = await bank_row(session, seeded, date=date(2026, 9, 26))
    log = FetchLog(monkeypatch)
    matches = await read_inbox_bank_matches(session, seeded.company_id, self.items(tx1, tx2, tx3, tx4))
    assert sorted(matches) == ["item-1", "item-2", "item-3"]
    m2 = matches["item-2"]
    assert (m2["transaction_id"], m2["date"], m2["basis"], m2["evidence_level"]) == (tx2, "2026-09-26", "rule_ocr_reference", "exakt")
    # The proposed rows together, not one read per item.
    for table in ("transactions", "invoice_payments", "supplier_invoice_payments", "invoice_inbox_items"):
      assert log.reads_of(table) == 1, table

  async def test_reads_nothing_when_no_item_has_a_standing_proposal(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    log = FetchLog(monkeypatch)
    assert await read_inbox_bank_matches(session, seeded.company_id, [ts_item(bank_match_transaction_id=None)]) == {}
    assert await read_inbox_bank_matches(session, seeded.company_id, []) == {}
    assert log.sql == []

  async def test_leaves_out_an_item_whose_row_was_booked_claimed_or_is_gone_and_keeps_the_rest(self, session: AsyncSession, seeded: Seeded) -> None:
    tx1 = await bank_row(session, seeded, journal_entry_id=uuid4())
    tx2 = await bank_row(session, seeded)
    gone = str(uuid4())
    matches = await read_inbox_bank_matches(session, seeded.company_id, self.items(tx1, tx2, gone, str(uuid4())))
    assert list(matches) == ["item-2"]

  async def test_leaves_out_an_item_whose_row_another_inbox_item_is_paired_with_or_a_payment_books(self, session: AsyncSession, seeded: Seeded) -> None:
    tx1, tx2, tx3 = await bank_row(session, seeded), await bank_row(session, seeded), await bank_row(session, seeded)
    await paid_by(session, seeded, "invoice_payments", tx3)
    await paired_item(session, seeded, tx1)
    matches = await read_inbox_bank_matches(session, seeded.company_id, self.items(tx1, tx2, tx3, str(uuid4())))
    assert list(matches) == ["item-2"]

  async def test_leaves_out_an_item_that_no_longer_reads_as_it_did_when_the_proposal_was_written(self, session: AsyncSession, seeded: Seeded) -> None:
    tx1 = await bank_row(session, seeded)
    stale = {**ts_item(id="item-1", bank_match_transaction_id=tx1), "extracted_data": {**READ, "totals": {"total": 990}}}
    assert await read_inbox_bank_matches(session, seeded.company_id, [stale]) == {}

  async def test_throws_on_a_failed_read_for_the_list_to_answer_without_proposals(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    failing_reads_of(monkeypatch, "transactions")
    with pytest.raises(RuntimeError, match="timeout"):
      await read_inbox_bank_matches(session, seeded.company_id, self.items(*(str(uuid4()) for _ in range(4))))

  async def test_scopes_every_read_to_the_company(self, session: AsyncSession, seeded: Seeded) -> None:
    tx1 = await bank_row(session, seeded)
    other = await seed(session, name="Annat AB")
    await paid_by(session, seeded, "invoice_payments", tx1, company_id=other.company_id)
    items = self.items(tx1, str(uuid4()), str(uuid4()), str(uuid4()))
    assert list(await read_inbox_bank_matches(session, seeded.company_id, items)) == ["item-1"]
    assert await read_inbox_bank_matches(session, other.company_id, items) == {}


@pytest.mark.asyncio
class TestSearchProposableBankRows:
  @staticmethod
  def search(**overrides: Any) -> BankRowSearch:
    base: dict[str, Any] = {
      "inbox_item_id": "item-1",
      "document_id": "doc-1",
      "direction": "out",
      "from_": "2026-07-03",
      "to": "2026-11-29",
      "currency": "SEK",
      "amount": 1250,
      "amount_sek": 1250,
      "converted_tolerance": 0.09,
    }
    return {**base, **overrides}  # type: ignore[return-value]

  async def ids(self, session: AsyncSession, seeded: Seeded, **overrides: Any) -> list[str]:
    return [r["id"] for r in await search_proposable_bank_rows(session, seeded.company_id, self.search(**overrides))]

  async def test_reads_debits_within_a_hair_of_the_amount_in_kronor_in_the_window(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await bank_row(session, seeded)
    edge_low = await bank_row(session, seeded, amount=Decimal("-1250.01"), date=date(2026, 7, 3))
    edge_high = await bank_row(session, seeded, amount=Decimal("-1249.99"), date=date(2026, 11, 29))
    await bank_row(session, seeded, amount=Decimal("-1250.02"))
    await bank_row(session, seeded, amount=Decimal("-1249.98"))
    await bank_row(session, seeded, date=date(2026, 7, 2))
    await bank_row(session, seeded, date=date(2026, 11, 30))
    await bank_row(session, seeded, currency=None, reference="null currency")
    await bank_row(session, seeded, journal_entry_id=uuid4())
    rows = await search_proposable_bank_rows(session, seeded.company_id, self.search())
    assert [r["id"] for r in rows if r["reference"] != "null currency"] == [edge_low, tx, edge_high]
    assert len(rows) == 4

  async def test_reads_credits_for_money_coming_back(self, session: AsyncSession, seeded: Seeded) -> None:
    credit = await bank_row(session, seeded, amount=Decimal("1249.99"))
    await bank_row(session, seeded)
    assert await self.ids(session, seeded, direction="in") == [credit]

  async def test_a_kronor_document_also_reads_rows_in_another_currency_kept_by_their_kronor_value(self, session: AsyncSession, seeded: Seeded) -> None:
    eur = await bank_row(session, seeded, currency="EUR", amount=-110, amount_sek=-1260)
    await bank_row(session, seeded, currency="EUR", amount=-200, amount_sek=-2300)
    await bank_row(session, seeded, currency="EUR", amount=110, amount_sek=1260)
    assert await self.ids(session, seeded) == [eur]

  async def test_a_foreign_document_reads_kronor_rows_by_its_kronor_value(self, session: AsyncSession, seeded: Seeded) -> None:
    sek = await bank_row(session, seeded, amount=-215)
    usd = await bank_row(session, seeded, currency="USD", amount=-20)
    await bank_row(session, seeded, currency="EUR", amount=-20)
    assert await self.ids(session, seeded, currency="USD", amount=20, amount_sek=210) == [usd, sek]

  async def test_without_a_kronor_value_reads_the_documents_own_currency_only(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await bank_row(session, seeded, amount=-210)
    log = FetchLog(monkeypatch)
    assert await self.ids(session, seeded, currency="USD", amount=20, amount_sek=None) == []
    assert log.reads_of("transactions") == 1

  async def test_drops_rows_something_else_claims_once_each(self, session: AsyncSession, seeded: Seeded) -> None:
    free = await bank_row(session, seeded)
    await bank_row(session, seeded, voucher_links=1)
    paid = await bank_row(session, seeded)
    await paid_by(session, seeded, "supplier_invoice_payments", paid)
    assert await self.ids(session, seeded) == [free]

  async def test_a_row_paired_with_this_very_item_stays(self, session: AsyncSession, seeded: Seeded) -> None:
    tx = await bank_row(session, seeded)
    mine = await paired_item(session, seeded, tx)
    assert await self.ids(session, seeded, inbox_item_id=str(mine)) == [tx]
    assert await self.ids(session, seeded) == []
