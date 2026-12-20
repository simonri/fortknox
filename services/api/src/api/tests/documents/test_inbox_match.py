"""src/lib/documents/inbox-match.ts: pairing an invoice-inbox item with a supplier or a bank transaction.

Accounted tested these through the v1 routes (inbox-item-matches.test.ts, ported with the agent module's operations);
these cases pin the shared implementation on real rows: the tenant check on both sides, the dry run that writes
nothing, and the document pin that is mirrored only onto a transaction without one.
"""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.documents.inbox_match import match_inbox_item_supplier, match_inbox_item_transaction
from api.tests.documents.conftest import insert_doc, row, seed
from api.tests.documents.test_document_actions import ctx_of, insert_item
from api.tests.fixtures.pg import Seeded, insert_transaction
from api.transactions import service as transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_supplier(session: AsyncSession, seeded: Seeded, name: str = "Leverantör AB") -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, :n, 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": seeded.user_id, "c": seeded.company_id, "n": name},
  )
  return supplier_id


@pytest.fixture
def completed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """completeInboxItemsForBookedTransaction (ported by banking.api.01): the transactions it was asked about, spied on
  around the real port (an unbooked transaction completes nothing)."""
  calls: list[str] = []
  real = transactions.complete_inbox_items_for_booked_transaction

  async def complete(session: Any, company_id: Any, tx_id: str) -> str | None:
    calls.append(tx_id)
    return await real(session, company_id, tx_id)

  monkeypatch.setattr(transactions, "complete_inbox_items_for_booked_transaction", complete)
  return calls


class TestMatchInboxItemSupplier:
  async def test_sets_the_supplier_hint_and_previews_it_without_writing(self, session: AsyncSession, seeded: Seeded) -> None:
    supplier = await insert_supplier(session, seeded)
    item = await insert_item(session, seeded)
    ctx = ctx_of(session, seeded)
    preview = await match_inbox_item_supplier(ctx, str(item), str(supplier), dry_run=True)
    assert preview == {
      "ok": True,
      "dryRun": True,
      "preview": {
        "inbox_item_id": str(item),
        "supplier_id": str(supplier),
        "supplier_name": "Leverantör AB",
        "previous_supplier_id": None,
        "changed": True,
      },
    }
    assert (await row(session, "SELECT matched_supplier_id FROM invoice_inbox_items WHERE id = :i", i=item)) == {"matched_supplier_id": None}
    assert await match_inbox_item_supplier(ctx, str(item), str(supplier)) == {"ok": True, "data": {"id": str(item), "matched_supplier_id": str(supplier)}}
    assert (await row(session, "SELECT matched_supplier_id FROM invoice_inbox_items WHERE id = :i", i=item)) == {"matched_supplier_id": supplier}
    again = await match_inbox_item_supplier(ctx, str(item), str(supplier), dry_run=True)
    assert again["preview"]["changed"] is False

  async def test_refuses_another_companys_supplier_or_item_and_a_malformed_id(self, session: AsyncSession, seeded: Seeded) -> None:
    other = await seed(session, name="Annat AB")
    mine = await insert_supplier(session, seeded)
    theirs = await insert_supplier(session, other)
    item = await insert_item(session, seeded)
    foreign_item = await insert_item(session, other)
    ctx = ctx_of(session, seeded)
    assert await match_inbox_item_supplier(ctx, str(item), str(theirs)) == {"ok": False, "code": "SUPPLIER_NOT_FOUND"}
    assert await match_inbox_item_supplier(ctx, str(item), "not-a-uuid") == {"ok": False, "code": "SUPPLIER_NOT_FOUND"}
    assert await match_inbox_item_supplier(ctx, str(foreign_item), str(mine)) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    assert await match_inbox_item_supplier(ctx, "not-a-uuid", str(mine)) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}


class TestMatchInboxItemTransaction:
  async def test_matches_and_pins_the_items_document_on_a_transaction_without_one(self, session: AsyncSession, seeded: Seeded, completed: list[str]) -> None:
    doc = await insert_doc(session, seeded)
    item = await insert_item(session, seeded, document_id=doc)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    ctx = ctx_of(session, seeded)
    preview = await match_inbox_item_transaction(ctx, str(item), str(tx), dry_run=True)
    assert preview["preview"] == {
      "inbox_item_id": str(item),
      "transaction_id": str(tx),
      "document_id": str(doc),
      "pins_document_on_transaction": True,
      "transaction_has_other_document": False,
    }
    assert completed == []
    assert await match_inbox_item_transaction(ctx, str(item), str(tx)) == {"ok": True, "data": {"id": str(item), "matched_transaction_id": str(tx)}}
    assert (await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx)) == {"document_id": doc}
    assert completed == [str(tx)]

  async def test_never_overwrites_a_transactions_own_document(self, session: AsyncSession, seeded: Seeded, completed: list[str]) -> None:
    pinned = await insert_doc(session, seeded)
    doc = await insert_doc(session, seeded)
    item = await insert_item(session, seeded, document_id=doc)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": pinned, "t": tx})
    ctx = ctx_of(session, seeded)
    preview = await match_inbox_item_transaction(ctx, str(item), str(tx), dry_run=True)
    assert (preview["preview"]["pins_document_on_transaction"], preview["preview"]["transaction_has_other_document"]) == (False, True)
    assert (await match_inbox_item_transaction(ctx, str(item), str(tx)))["ok"] is True
    assert (await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx)) == {"document_id": pinned}

  async def test_refuses_another_companys_transaction_or_item(self, session: AsyncSession, seeded: Seeded, completed: list[str]) -> None:
    other = await seed(session, name="Annat AB")
    item = await insert_item(session, seeded)
    foreign_item = await insert_item(session, other)
    mine = await insert_transaction(session, seeded.company_id, seeded.user_id)
    theirs = await insert_transaction(session, other.company_id, other.user_id)
    ctx = ctx_of(session, seeded)
    assert await match_inbox_item_transaction(ctx, str(item), str(theirs)) == {"ok": False, "code": "TX_CATEGORIZE_TX_NOT_FOUND"}
    assert await match_inbox_item_transaction(ctx, str(foreign_item), str(mine)) == {"ok": False, "code": "INBOX_ITEM_NOT_FOUND"}
    assert completed == []

  async def test_refuses_before_writing_when_the_fit_check_refuses_and_does_not_judge_the_row_it_already_has(
    self, session: AsyncSession, seeded: Seeded, completed: list[str]
  ) -> None:
    doc = await insert_doc(session, seeded)
    item = await insert_item(session, seeded, document_id=doc)
    tx = await insert_transaction(session, seeded.company_id, seeded.user_id)
    asked: list[tuple[str, dict[str, Any]]] = []

    async def refuse(document_id: str, tx_row: dict[str, Any]) -> dict[str, Any] | None:
      asked.append((document_id, tx_row))
      return {"code": "DOCUMENT_FITS_ANOTHER_PURCHASE", "details": {"reason": "amount"}}

    ctx = ctx_of(session, seeded)
    assert await match_inbox_item_transaction(ctx, str(item), str(tx), fit_check=refuse) == {
      "ok": False,
      "code": "DOCUMENT_FITS_ANOTHER_PURCHASE",
      "details": {"reason": "amount"},
    }
    # The check sees the document and the row with what it compares: amounts, currency, texts, date.
    assert [d for d, _ in asked] == [str(doc)]
    assert {"amount", "currency", "description", "merchant_name", "date", "instructed_amount"} <= set(asked[0][1])
    assert (await row(session, "SELECT matched_transaction_id FROM invoice_inbox_items WHERE id = :i", i=item)) == {"matched_transaction_id": None}
    assert (await row(session, "SELECT document_id FROM transactions WHERE id = :t", t=tx)) == {"document_id": None}
    assert completed == []

    # Matched to its row already: not judged again.
    await session.execute(text("UPDATE invoice_inbox_items SET matched_transaction_id = :t WHERE id = :i"), {"t": tx, "i": item})
    assert (await match_inbox_item_transaction(ctx, str(item), str(tx), fit_check=refuse))["ok"] is True
    assert len(asked) == 1
