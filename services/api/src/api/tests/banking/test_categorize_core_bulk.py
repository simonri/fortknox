"""Port of src/lib/transactions/__tests__/categorize-core.bulk.test.ts (24): BulkBookInboxSchema and
bulk_book_matched_inbox_items (api.transactions.categorize_core), the "Bokför valda hoppar över" contract.

The TS mocked the category mapping, the engine, the duplicate guard and the counterparty template, and queued every
other answer; the inbox items, transactions, settings, cash accounts and the covering fiscal period are database rows
here (api.tests.banking.categorize_core_world). The mocked engine's `{ id: 'je-1' }` is a real posted verifikat per
booking, so two bookings carry two distinct ids.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.common.api_schemas.banking import BulkBookInboxSchema
from api.common.zod import safe_parse, zod_output
from api.models.user import User
from api.tests.banking.categorize_core_world import Core, core, set_settings, tx
from api.tests.banking.conftest import insert_cash_account, insert_inbox_item, replica
from api.tests.ledger.conftest import insert_period
from api.transactions.categorize_core import bulk_book_matched_inbox_items
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["core"]

ITEM = "11111111-1111-4111-8111-111111111111"
MAPPING = {
  "rule": None,
  "debit_account": "5420",
  "credit_account": "1930",
  "risk_level": "LOW",
  "confidence": 1,
  "requires_review": False,
  "default_private": False,
  "vat_lines": [],
  "description": "Programvara",
}


@pytest.fixture
def world(core: Core) -> Core:
  core.mapping = lambda *_args: dict(MAPPING)
  return core


async def item(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  if "channel_context" in columns:
    columns["channel_context"] = json.dumps(columns["channel_context"])
  async with replica(session):
    return str(await insert_inbox_item(session, company, user.id, **columns))


async def bookable(c: Core, *, amount: Any = "-700.28", tx_date: date = date(2026, 6, 1), cash_account_id: Any = None, **item_columns: Any) -> tuple[str, str]:
  """A matched, unbooked inbox item and its transaction, in a company with settings and an open 2026 period."""
  await set_settings(c.session, c.company, entity_type="aktiebolag", fiscal_year_start_month=1, vat_registered=None)
  if not await c.session.scalar(_period_sql(), {"c": c.company}):
    await insert_period(c.session, c.company, c.user.id)
  tx_id = await tx(c.session, c.company, c.user, amount=amount, tx_date=tx_date, cash_account_id=cash_account_id)
  item_id = await item(c.session, c.company, c.user, matched_transaction_id=UUID(tx_id), **item_columns)
  return item_id, tx_id


def _period_sql() -> Any:
  from sqlalchemy import text

  return text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2026-01-01'")


# ── BulkBookInboxSchema ──────────────────────────────────────────────────────────────────────────────────────────


def test_schema_accepts_a_valid_payload() -> None:
  r = safe_parse(BulkBookInboxSchema, {"item_ids": [ITEM], "category": "expense_software", "vat_treatment": "reverse_charge"})
  assert r.success is True


def test_schema_accepts_persisted_params_with_explicit_nulls_and_normalizes_them_to_undefined() -> None:
  # The bulk_book_inbox_items pending operation persists absent optionals as explicit JSON null.
  r = safe_parse(
    BulkBookInboxSchema,
    {
      "item_ids": [ITEM],
      "category": "expense_software",
      "vat_treatment": None,
      "vat_amount": None,
      "notes": None,
      "allow_duplicate": False,
      "dimensions": None,
    },
  )
  assert r.success is True
  data = zod_output(r.data)
  # null must not leak downstream to categorize_matched_transaction.
  for key in ("vat_treatment", "vat_amount", "notes", "dimensions"):
    assert key not in data


def test_schema_accepts_a_shared_dimensions_bag_and_rejects_a_malformed_one() -> None:
  ok = safe_parse(BulkBookInboxSchema, {"item_ids": [ITEM], "category": "expense_software", "dimensions": {"6": "P001"}})
  assert ok.success is True
  assert zod_output(ok.data)["dimensions"] == {"6": "P001"}
  # Key must be a SIE dim number: 'projekt' is not.
  bad = safe_parse(BulkBookInboxSchema, {"item_ids": [ITEM], "category": "expense_software", "dimensions": {"projekt": "P001"}})
  assert bad.success is False


def test_schema_rejects_an_empty_item_ids_array() -> None:
  assert safe_parse(BulkBookInboxSchema, {"item_ids": [], "category": "expense_software"}).success is False


def test_schema_rejects_a_missing_category() -> None:
  assert safe_parse(BulkBookInboxSchema, {"item_ids": ["11111111-1111-1111-1111-111111111111"]}).success is False


def test_schema_rejects_an_invalid_category() -> None:
  r = safe_parse(BulkBookInboxSchema, {"item_ids": ["11111111-1111-1111-1111-111111111111"], "category": "expense_unicorns"})
  assert r.success is False


def test_schema_rejects_an_invalid_vat_treatment() -> None:
  r = safe_parse(BulkBookInboxSchema, {"item_ids": ["11111111-1111-1111-1111-111111111111"], "category": "expense_software", "vat_treatment": "omvänd"})
  assert r.success is False


def test_schema_rejects_more_than_200_items() -> None:
  ids = [f"id-{i}" for i in range(201)]
  assert safe_parse(BulkBookInboxSchema, {"item_ids": ids, "category": "expense_software"}).success is False


# ── skip classification (never errors) ────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_skips_an_item_that_is_not_found(world: Core) -> None:
  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"category": "expense_software", "item_ids": ["missing"]})
  assert result["booked"] == []
  assert result["skipped"] == [{"item_id": "missing", "reason": "not_found"}]
  assert world.created == []


@pytest.mark.asyncio
async def test_skips_an_item_whose_staged_extraction_is_still_in_flight(world: Core) -> None:
  # Staged upload: extracted_data NULL while the deferred worker runs. Matched or not, it must not book.
  item_id, _ = await bookable(world, status="processing")
  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"category": "expense_software", "item_ids": [item_id]})
  assert result["booked"] == []
  assert result["skipped"] == [{"item_id": item_id, "reason": "extraction_in_progress"}]
  assert world.created == []


@pytest.mark.asyncio
async def test_skips_an_item_already_booked(world: Core) -> None:
  item_id, _ = await bookable(world, created_journal_entry_id=UUID("00000000-0000-4000-8000-00000000e0e0"))
  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"category": "expense_software", "item_ids": [item_id]})
  assert result["booked"] == []
  assert result["skipped"] == [{"item_id": item_id, "reason": "already_booked"}]
  assert world.created == []


@pytest.mark.asyncio
async def test_skips_an_item_linked_to_a_supplier_invoice(world: Core) -> None:
  item_id, _ = await bookable(world, created_supplier_invoice_id=UUID("00000000-0000-4000-8000-00000000f1f1"))
  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"category": "expense_software", "item_ids": [item_id]})
  assert result["booked"] == []
  assert result["skipped"] == [{"item_id": item_id, "reason": "is_supplier_invoice"}]
  assert world.created == []


@pytest.mark.asyncio
async def test_skips_an_item_without_a_matched_transaction(world: Core) -> None:
  item_id = await item(world.session, world.company, world.user)
  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"category": "expense_software", "item_ids": [item_id]})
  assert result["booked"] == []
  assert result["skipped"] == [{"item_id": item_id, "reason": "not_matched"}]
  assert world.created == []


# ── booking ──────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_books_a_matched_unbooked_item_against_its_transaction(world: Core) -> None:
  item_id, tx_id = await bookable(world)

  result = await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "vat_treatment": "reverse_charge"}
  )

  assert result["skipped"] == []
  assert result["booked"] == [{"item_id": item_id, "transaction_id": tx_id, "journal_entry_id": world.journal_entry_ids[0]}]
  assert len(world.created) == 1
  # The shared core received the chosen category + reverse-charge treatment, vat_registered as loaded (none) and no
  # reverse-charge kind (the EU-services basis default applies).
  (args,) = world.mapping_calls
  assert args[0] == "expense_software"
  assert args[1]["id"] == tx_id
  assert args[2:] == (True, "aktiebolag", "reverse_charge", None, None, None)


@pytest.mark.asyncio
async def test_books_against_the_linked_cash_account_instead_of_the_1930_mapping_default(world: Core) -> None:
  cash = await insert_cash_account(world.session, world.company, ledger_account="1931", currency="SEK")
  item_id, tx_id = await bookable(world, cash_account_id=cash)

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  (created,) = world.created
  assert (str(created["company_id"]), str(created["user_id"])) == (str(world.company), str(world.user.id))
  assert created["transaction"]["id"] == tx_id
  assert created["transaction"]["cash_account_id"] == str(cash)
  assert (created["mapping"]["debit_account"], created["mapping"]["credit_account"]) == ("5420", "1931")
  assert created["notes"] is None


@pytest.mark.asyncio
async def test_forwards_the_shared_dimensions_bag_onto_every_booked_mapping_result(world: Core) -> None:
  item_id, tx_id = await bookable(world, amount=-700)

  result = await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "dimensions": {"6": "P001"}}
  )

  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  (created,) = world.created
  assert created["transaction"]["id"] == tx_id
  assert created["mapping"]["dimensions"] == {"6": "P001"}
  assert created["notes"] is None


@pytest.mark.asyncio
async def test_books_the_matched_item_and_skips_the_unmatched_one_in_a_mixed_batch(world: Core) -> None:
  i1 = await item(world.session, world.company, world.user)
  i2, tx2 = await bookable(world, amount=-25, tx_date=date(2026, 6, 2))

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [i1, i2], "category": "expense_software"})

  assert result["skipped"] == [{"item_id": i1, "reason": "not_matched"}]
  assert result["booked"] == [{"item_id": i2, "transaction_id": tx2, "journal_entry_id": world.journal_entry_ids[0]}]
  assert len(world.created) == 1


# ── WhatsApp channel-context notes threading ───────────────────────────────────────────────────────────────────

WA_CONTEXT = {
  "channel": "whatsapp",
  "representation": {
    "participants": [{"name": "Anna Berg", "company": "Volvo"}, {"name": "Jakob W", "company": None}],
    "purpose": "uppföljning av avtal",
    "event_date": None,
    "raw_answer": "raw",
    "answered_at": "2026-08-01T12:00:00Z",
  },
}
RENDERED = "Representation: Anna Berg (Volvo), Jakob W · Syfte: uppföljning av avtal"


@pytest.mark.asyncio
async def test_threads_the_rendered_channel_context_into_the_verifikat_notes(world: Core) -> None:
  item_id, tx_id = await bookable(world, amount=-700, channel_context=WA_CONTEXT)

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  (created,) = world.created
  assert created["transaction"]["id"] == tx_id
  assert created["notes"] == RENDERED


@pytest.mark.asyncio
async def test_keeps_the_shared_batch_note_and_the_per_item_channel_context(world: Core) -> None:
  item_id, _ = await bookable(world, amount=-700, channel_context=WA_CONTEXT)

  await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "notes": "Gemensam batchanteckning"}
  )

  assert world.created[0]["notes"] == f"Gemensam batchanteckning · {RENDERED}"


@pytest.mark.asyncio
async def test_does_not_thread_an_unreviewed_photo_caption_into_the_verifikat_notes(world: Core) -> None:
  # The photo caption is chat text nobody reviewed; burning it into a posted verifikat description would need a
  # formal rättelse to undo.
  item_id, _ = await bookable(world, amount=-700, channel_context={"channel": "whatsapp", "caption": "kvittot från igår, Annas sjukbesök, hon betalade"})

  await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "notes": "Gemensam batchanteckning"}
  )

  assert world.created[0]["notes"] == "Gemensam batchanteckning"
  assert "sjukbesök" not in world.created[0]["notes"]


@pytest.mark.asyncio
async def test_threads_the_answered_parts_of_a_captioned_item_and_drops_the_caption(world: Core) -> None:
  item_id, _ = await bookable(world, amount=-700, channel_context={**WA_CONTEXT, "caption": "random bildtext"})

  await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert world.created[0]["notes"] == RENDERED


@pytest.mark.asyncio
async def test_passes_notes_through_unchanged_for_items_without_channel_context(world: Core) -> None:
  item_id, _ = await bookable(world, amount=-700)

  await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "notes": "Bara batchanteckningen"}
  )

  assert world.created[0]["notes"] == "Bara batchanteckningen"


# ── intra-batch duplicate handling ──────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_books_both_distinct_transactions_that_share_date_and_amount_in_one_bulk_run(world: Core) -> None:
  i1, tx1 = await bookable(world)
  i2, tx2 = await bookable(world)

  # The guard WOULD flag tx-2 as a duplicate of tx-1's fresh verifikat unless tx-1 is excluded as a same-batch sibling.
  def detect(target: dict[str, Any], exclude: Any) -> Any:
    if target["id"] == tx2 and tx1 not in ((exclude or {}).get("excludeTransactionIds") or []):
      return {"transaction_id": tx1, "journal_entry_id": "je-1", "voucher_label": "A1", "entry_date": "2026-06-01", "description": None, "amount": 700.28}
    return None

  world.duplicate = detect

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [i1, i2], "category": "expense_software"})

  assert result["skipped"] == []
  je1, je2 = world.journal_entry_ids
  assert result["booked"] == [
    {"item_id": i1, "transaction_id": tx1, "journal_entry_id": je1},
    {"item_id": i2, "transaction_id": tx2, "journal_entry_id": je2},
  ]
  assert len(world.created) == 2
  # The SECOND booking was handed tx-1 (and its verifikat) as an intra-batch exclusion; the first an empty set.
  first = next(ex for target, ex in world.detect_calls if target["id"] == tx1)
  second = next(ex for target, ex in world.detect_calls if target["id"] == tx2)
  assert first == {"excludeTransactionIds": [], "excludeJournalEntryIds": []}
  assert second == {"excludeTransactionIds": [tx1], "excludeJournalEntryIds": [je1]}


@pytest.mark.asyncio
async def test_still_skips_a_pre_existing_already_booked_duplicate(world: Core) -> None:
  # A duplicate that existed BEFORE this batch is absent from the (empty) exclusion set: refused (409), skipped.
  world.duplicate = {
    "transaction_id": "tx-preexisting",
    "journal_entry_id": "je-old",
    "voucher_label": "A9",
    "entry_date": "2026-06-01",
    "description": None,
    "amount": 700.28,
  }
  item_id, _ = await bookable(world)

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert result["booked"] == []
  assert len(result["skipped"]) == 1
  assert result["skipped"][0]["item_id"] == item_id
  assert result["skipped"][0]["reason"] == "already_booked_or_duplicate"
  assert world.created == []
