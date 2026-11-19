"""bulk_book_matched_inbox_items through the real engine (no TS counterpart: the TS suites mock the engine).

A per-item raise is caught and the batch goes on: when the period-lock trigger refuses item 1's verifikat, item 2
must still book on the same session, through the real create_transaction_journal_entry, the CAS link (with its
bank-anchor trigger) and the underlag propagation. The counterparty template is learned for real; only the duplicate guard stays faked.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.counterparty_templates import upsert_counterparty_template
from api.bookkeeping.transaction_entries import create_transaction_journal_entry
from api.tests.banking.categorize_core_world import Core, core, set_settings, tx
from api.tests.banking.conftest import fetch_row, insert_inbox_item, replica
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions import categorize_core as core_module
from api.transactions.categorize_core import bulk_book_matched_inbox_items
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


async def matched_item(c: Core, tx_date: date) -> tuple[str, str]:
  tx_id = await tx(c.session, c.company, c.user, amount=-1250, amount_sek=-1250, exchange_rate=1, tx_date=tx_date, description="ADOBE")
  async with replica(c.session):
    item_id = str(await insert_inbox_item(c.session, c.company, c.user.id, matched_transaction_id=UUID(tx_id)))
  return item_id, tx_id


async def test_a_refused_verifikat_skips_its_item_and_the_next_item_still_books(core: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(core_module, "create_transaction_journal_entry", create_transaction_journal_entry)
  monkeypatch.setattr(core_module, "upsert_counterparty_template", upsert_counterparty_template)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1, vat_registered=True)
  for account in ("1930", "2641", "5420"):
    await insert_account(core.session, core.company, core.user.id, account)
  locked = await insert_period(core.session, core.company, core.user.id, start=date(2025, 1, 1), end=date(2025, 12, 31))
  await insert_period(core.session, core.company, core.user.id)
  # A locked_at-only lock: find_fiscal_period still answers the period, and the database refuses the verifikat.
  await core.session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :p"), {"p": locked})
  i1, tx1 = await matched_item(core, date(2025, 6, 10))
  i2, tx2 = await matched_item(core, date(2026, 6, 10))

  result: dict[str, Any] = dict(
    await bulk_book_matched_inbox_items(core.session, core.user.id, core.company, {"item_ids": [i1, i2], "category": "expense_software"})
  )

  ((skip),) = result["skipped"]
  assert skip["item_id"] == i1
  assert skip["reason"] == "error"
  assert "locked/closed fiscal period" in skip["detail"]
  ((booked),) = result["booked"]
  assert (booked["item_id"], booked["transaction_id"]) == (i2, tx2)
  stored = await fetch_row(core.session, "transactions", UUID(tx2))
  assert str(stored["journal_entry_id"]) == booked["journal_entry_id"]
  entry = await fetch_row(core.session, "journal_entries", UUID(booked["journal_entry_id"]))
  assert (entry["status"], entry["source_type"]) == ("posted", "bank_transaction")
  # The matched underlag was consumed by the booking.
  item = await fetch_row(core.session, "invoice_inbox_items", UUID(i2))
  assert str(item["created_journal_entry_id"]) == booked["journal_entry_id"]
  assert (await fetch_row(core.session, "transactions", UUID(tx1)))["journal_entry_id"] is None
  learned = await core.session.scalar(text("SELECT count(*) FROM categorization_templates WHERE company_id = :c"), {"c": core.company})
  assert learned == 1
