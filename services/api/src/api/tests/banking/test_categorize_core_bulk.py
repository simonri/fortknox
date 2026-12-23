"""Port of src/lib/transactions/__tests__/categorize-core.bulk.test.ts (45): BulkBookInboxSchema and
bulk_book_matched_inbox_items (api.transactions.categorize_core), the "Bokför valda hoppar över" contract.

The TS mocked the category mapping, the engine, the duplicate guard and the counterparty template, and queued every
other answer; the inbox items, transactions, settings, cash accounts and the covering fiscal period are database rows
here (api.tests.banking.categorize_core_world). The mocked engine's `{ id: 'je-1' }` is a real posted verifikat per
booking, so two bookings carry two distinct ids.

The pair guard, the reverse-charge box per item and the seller-VAT check wait for banking.delta.17 (on agent's
inbox-pair-guard and vat's reverse-charge-box); those cases read real rows, bar the pair guard, faked on the assumed seam
categorize_core.refuse_when_pair_booked. The decision per booked underlag (agent's suggestion-log/inbox) waits for the same
chunk, faked on categorize_core.snapshot_inbox_extraction, load_entry_lines and record_inbox_decision.
"""

import json
import re
from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.common.api_schemas.banking import BulkBookInboxSchema
from api.common.zod import safe_parse, zod_output
from api.models.user import User
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, missing_sek_value_error, set_settings, tx
from api.tests.banking.conftest import insert_cash_account, insert_document, insert_inbox_item, replica
from api.tests.banking.match_fakes import insert_supplier
from api.tests.ledger.conftest import insert_period
from api.transactions import categorize_core as core_module
from api.transactions.categorize_core import BulkBookInboxFiledVatAskOnly, BulkBookInboxFiledVatQuestion, bulk_book_matched_inbox_items
from sqlalchemy import text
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
  if "extracted_data" in columns:
    columns["extracted_data"] = json.dumps(columns["extracted_data"])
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


@pytest.mark.asyncio
@behind_categorize_core("refuseWhenPairBooked")
async def test_skips_an_item_whose_other_half_of_the_purchase_is_booked_already_naming_that_verifikat(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  asked: list[tuple[str, str]] = []

  async def refuse_when_pair_booked(_session: Any, company_id: Any, item_id: Any) -> dict[str, Any]:
    asked.append((str(company_id), str(item_id)))
    return {
      "ok": False,
      "code": "INBOX_ITEM_PAIR_ALREADY_BOOKED",
      "details": {},
      "message_sv": "Kvittot från samma köp är redan bokfört på verifikat A66. Lägg till det här underlaget där i stället, så bokförs köpet inte två gånger.",
      "message_en": "x",
    }

  monkeypatch.setattr(core_module, "refuse_when_pair_booked", refuse_when_pair_booked)
  item_id, _ = await bookable(world)

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert result["booked"] == []
  (skip,) = result["skipped"]
  assert (skip["item_id"], skip["reason"]) == (item_id, "pair_already_booked")
  assert "A66" in skip["detail"]
  assert asked == [(str(world.company), item_id)]
  assert world.created == []


# ── booking ──────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@behind_categorize_core("the item's own seller gives the reverse-charge box")
async def test_books_a_matched_unbooked_item_against_its_transaction(world: Core) -> None:
  item_id, tx_id = await bookable(world, extracted_data={"supplier": {"vatNumber": "DE123456789"}})

  result = await bulk_book_matched_inbox_items(
    world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software", "vat_treatment": "reverse_charge"}
  )

  assert result["skipped"] == []
  assert result["booked"] == [{"item_id": item_id, "transaction_id": tx_id, "journal_entry_id": world.journal_entry_ids[0]}]
  assert len(world.created) == 1
  # The shared core received the chosen category + reverse-charge treatment, vat_registered as loaded (none) and the
  # box the item's own seller gives: an EU service, ruta 21.
  (args,) = world.mapping_calls
  assert args[0] == "expense_software"
  assert args[1]["id"] == tx_id
  assert args[2:] == (True, "aktiebolag", "reverse_charge", None, None, "eu_services")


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


# ── the reverse-charge box per item ─────────────────────────────────────────────────────────────────────────────

SE_ABROAD = {"vatNumber": "SE502012345601", "address": "38 Example Avenue, L-1855 Luxembourg"}
US_SELLER = {"vatNumber": None, "address": "1 Example Ave, Austin, TX 78701"}
box_per_item = behind_categorize_core("reverseChargeBoxFor per underlag")


async def rc_item(c: Core, supplier: dict[str, Any] | None, **columns: Any) -> tuple[str, str]:
  return await bookable(c, amount=-500, tx_date=date(2026, 10, 1), extracted_data={"supplier": supplier} if supplier else None, **columns)


async def reverse_charge(c: Core, *item_ids: str, category: str = "expense_software") -> Any:
  return await bulk_book_matched_inbox_items(
    c.session, c.user.id, c.company, {"item_ids": list(item_ids), "category": category, "vat_treatment": "reverse_charge"}
  )


def kinds(c: Core) -> list[Any]:
  """The reverse-charge kind each build_mapping_result_from_category call received (its 8th argument)."""
  return [call[7] for call in c.mapping_calls]


def left_out(result: Any, item_id: str, reason: str = "reverse_charge_box_unknown") -> str:
  assert result["booked"] == []
  (skip,) = result["skipped"]
  assert (skip["item_id"], skip["reason"]) == (item_id, reason)
  return str(skip["detail"])


@pytest.mark.asyncio
@box_per_item
async def test_books_a_service_from_a_us_seller_in_ruta_22(world: Core) -> None:
  item_id, _ = await rc_item(world, US_SELLER)
  result = await reverse_charge(world, item_id)
  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  assert kinds(world) == ["non_eu_services"]


@pytest.mark.asyncio
@box_per_item
async def test_books_goods_from_an_eu_seller_in_ruta_20(world: Core) -> None:
  item_id, _ = await rc_item(world, {"vatNumber": "DE123456789"})
  result = await reverse_charge(world, item_id, category="expense_equipment")
  assert len(result["booked"]) == 1
  assert kinds(world) == ["eu_goods"]


@pytest.mark.asyncio
@box_per_item
async def test_skips_an_item_whose_seller_country_cannot_be_read_and_books_nothing(world: Core) -> None:
  item_id, _ = await rc_item(world, {"vatNumber": None, "address": None})
  assert "land går inte att läsa" in left_out(await reverse_charge(world, item_id), item_id)
  assert world.created == []
  assert world.mapping_calls == []


@pytest.mark.asyncio
@box_per_item
async def test_reads_a_matched_supplier_cards_foreign_type_when_the_reading_names_no_country(world: Core) -> None:
  supplier = await insert_supplier(world.session, world.company, world.user.id, supplier_type="non_eu_business")
  item_id, _ = await rc_item(world, {"vatNumber": None}, matched_supplier_id=supplier)
  result = await reverse_charge(world, item_id)
  assert len(result["booked"]) == 1
  assert kinds(world) == ["non_eu_services"]


@pytest.mark.asyncio
@box_per_item
async def test_leaves_out_goods_sold_under_a_swedish_vat_number_with_an_address_abroad_whatever_the_card_says(world: Core) -> None:
  supplier = await insert_supplier(world.session, world.company, world.user.id, supplier_type="eu_business")
  item_id, _ = await rc_item(world, SE_ABROAD, matched_supplier_id=supplier)
  assert re.search("svenskt momsnummer.*ruta 23", left_out(await reverse_charge(world, item_id, category="expense_equipment"), item_id))
  assert world.mapping_calls == []


@pytest.mark.asyncio
@box_per_item
async def test_leaves_out_goods_when_another_item_matched_to_the_row_shows_a_swedish_vat_number_abroad(world: Core) -> None:
  item_id, tx_id = await rc_item(world, {"vatNumber": "DE123456789"})
  await item(world.session, world.company, world.user, matched_transaction_id=UUID(tx_id), extracted_data={"supplier": SE_ABROAD})
  assert re.search("svenskt momsnummer.*ruta 23", left_out(await reverse_charge(world, item_id, category="expense_equipment"), item_id))
  assert world.mapping_calls == []


async def row_document(c: Core, tx_id: str, supplier: dict[str, Any]) -> None:
  """The bank row's own document, read with this seller."""
  async with replica(c.session):
    doc = await insert_document(c.session, c.company, c.user.id)
    await c.session.execute(
      text("UPDATE document_attachments SET extracted_data = CAST(:d AS jsonb) WHERE id = :id"), {"d": json.dumps({"supplier": supplier}), "id": doc}
    )
    await c.session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"d": doc, "t": UUID(tx_id)})


@pytest.mark.asyncio
@box_per_item
async def test_leaves_out_goods_boxed_by_an_eu_card_when_the_rows_own_document_shows_a_swedish_vat_number_abroad(world: Core) -> None:
  supplier = await insert_supplier(world.session, world.company, world.user.id, supplier_type="eu_business")
  item_id, tx_id = await rc_item(world, None, matched_supplier_id=supplier)
  await row_document(world, tx_id, SE_ABROAD)
  assert re.search("svenskt momsnummer.*ruta 23", left_out(await reverse_charge(world, item_id, category="expense_equipment"), item_id))
  assert world.mapping_calls == []


@pytest.mark.asyncio
@box_per_item
async def test_leaves_out_goods_whose_rows_underlag_could_not_be_read_and_books_nothing(world: Core) -> None:
  item_id, tx_id = await rc_item(world, {"vatNumber": "DE123456789"})
  await row_document(world, tx_id, {"vatNumber": "DE123456789"})
  # The read of the row's document fails for real: its column is gone.
  await world.session.execute(text("ALTER TABLE document_attachments RENAME COLUMN extracted_data TO extracted_data_gone"))
  detail = left_out(await reverse_charge(world, item_id, category="expense_equipment"), item_id, "error")
  assert "kunde inte läsas" in detail
  assert world.mapping_calls == []


@pytest.mark.asyncio
@box_per_item
async def test_books_each_item_of_a_mixed_run_in_its_own_box_and_leaves_out_the_one_it_cannot_place(world: Core) -> None:
  eu, _ = await rc_item(world, {"vatNumber": "IE1234567T"})
  us, _ = await rc_item(world, {**US_SELLER, "iban": None})
  unknown, _ = await rc_item(world, None)
  se, _ = await rc_item(world, {"orgNumber": "556677-8899"})

  result = await reverse_charge(world, eu, us, unknown, se)

  assert [b["item_id"] for b in result["booked"]] == [eu, us]
  assert kinds(world) == ["eu_services", "non_eu_services"]
  assert [(s["item_id"], s["reason"]) for s in result["skipped"]] == [(unknown, "reverse_charge_box_unknown"), (se, "reverse_charge_box_unknown")]
  assert "Säljaren är svensk" in result["skipped"][1]["detail"]


@pytest.mark.asyncio
@behind_categorize_core("sellerChargedVat")
async def test_skips_an_item_whose_reading_shows_the_seller_charged_vat_naming_the_charge(world: Core) -> None:
  # #94: omvänd skattskyldighet only covers a purchase the seller charged no VAT on.
  total, _ = await bookable(world, extracted_data={"supplier": {"vatNumber": "IE1234567T"}, "totals": {"vatAmount": 23}, "invoice": {"currency": "EUR"}})
  breakdown, _ = await bookable(
    world, extracted_data={"supplier": {"vatNumber": "IE1234567T"}, "totals": {"vatAmount": 0}, "vatBreakdown": [{"rate": 0.23, "amount": 11.5}]}
  )

  result = await reverse_charge(world, total, breakdown)

  assert result["booked"] == []
  assert [(s["item_id"], s["reason"]) for s in result["skipped"]] == [(total, "reverse_charge_seller_vat"), (breakdown, "reverse_charge_seller_vat")]
  assert "debiterat moms (23 EUR)" in result["skipped"][0]["detail"]
  assert "(11,5)" in result["skipped"][1]["detail"]
  assert world.mapping_calls == []


async def standard_25(c: Core, item_id: str) -> Any:
  return await bulk_book_matched_inbox_items(
    c.session, c.user.id, c.company, {"item_ids": [item_id], "category": "expense_software", "vat_treatment": "standard_25"}
  )


@pytest.mark.asyncio
async def test_books_the_same_reading_under_its_own_vat_only_reverse_charge_is_refused(world: Core) -> None:
  item_id, _ = await bookable(world, extracted_data={"totals": {"vatAmount": 100}})
  result = await standard_25(world, item_id)
  assert result["skipped"] == []
  assert len(result["booked"]) == 1


@pytest.mark.asyncio
async def test_reads_no_box_for_a_treatment_other_than_reverse_charge(world: Core) -> None:
  item_id, _ = await rc_item(world, None)
  result = await standard_25(world, item_id)
  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  assert kinds(world) == [None]


# ── a foreign row without a SEK value ───────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_skips_a_foreign_row_without_a_sek_value_as_missing_sek_value_and_books_nothing(world: Core) -> None:
  # Agent feedback seq 887729: "no account mapping" would send the user to the wrong fix.
  item_id, tx_id = await bookable(world, amount=-200)
  await world.session.execute(text("UPDATE transactions SET currency = 'CAD', amount_sek = NULL, exchange_rate = NULL WHERE id = :t"), {"t": UUID(tx_id)})
  world.entry = missing_sek_value_error()

  result = await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [item_id], "category": "expense_software"})

  assert result["booked"] == []
  (skip,) = result["skipped"]
  assert (skip["item_id"], skip["reason"]) == (item_id, "missing_sek_value")
  assert "saknar SEK-belopp och växelkurs" in skip["detail"]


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
@behind_categorize_core("recordInboxDecision per booked underlag")
async def test_records_a_decision_for_each_booked_underlag_beside_its_bank_lines(world: Core, monkeypatch: pytest.MonkeyPatch) -> None:
  """The pin's addition to the case above: each booked underlag gets its own decision row, in batch order."""
  recorded: list[tuple[Any, ...]] = []

  async def snapshot(_session: Any, company_id: Any, item: Any) -> dict[str, Any]:
    return {"companyId": str(company_id), "inboxItemId": str(item["id"]), "documentId": item.get("document_id"), "extraction": None, "model": None}

  async def entry_lines(*_args: Any) -> list[Any]:
    return []

  async def record(_session: Any, *args: Any) -> None:
    recorded.append(args)

  monkeypatch.setattr(core_module, "snapshot_inbox_extraction", snapshot)
  monkeypatch.setattr(core_module, "load_entry_lines", entry_lines)
  monkeypatch.setattr(core_module, "record_inbox_decision", record)
  i1, _ = await bookable(world)
  i2, _ = await bookable(world)

  await bulk_book_matched_inbox_items(world.session, world.user.id, world.company, {"item_ids": [i1, i2], "category": "expense_software"})

  assert [snapshot_["inboxItemId"] for snapshot_, *_ in recorded] == [i1, i2]
  _, booking, _user_id, checks = recorded[0]
  assert booking["journal_entry_id"] == world.journal_entry_ids[0]
  # Its guards are the bank line's booking's, the item's own unbooked state first.
  assert checks == [{"id": check, "result": "pass", "detail": None} for check in ("already_booked", "duplicate", "counter_legs", "chart", "period_lock")]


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


# ── the filed-momsperiod question ───────────────────────────────────────────────────────────────────────────────

WARNING: dict[str, Any] = {
  "code": "VAT_PERIOD_ALREADY_FILED",
  "message_sv": "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11). "
  + "Görs bokningen kan deklarationen behöva rättas.",
  "message_en": "en",
  "details": {},
}


class FiledVat:
  """The door's question, recording what it is asked and told; `answer` is a warning, None, or a function of the row."""

  def __init__(self, answer: Callable[[str], dict[str, Any] | None] | dict[str, Any] | None) -> None:
    self.answer = answer
    self.asked: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    self.recorded: list[tuple[str, Any]] = []

  async def ask(self, transaction_id: str, input_: dict[str, Any], options: dict[str, Any]) -> dict[str, Any] | None:
    self.asked.append((transaction_id, input_, options))
    return self.answer(transaction_id) if callable(self.answer) else self.answer

  async def record(self, journal_entry_id: str, warning: Any) -> None:
    self.recorded.append((journal_entry_id, warning))

  def question(self, *, confirmed: bool) -> BulkBookInboxFiledVatQuestion:
    return BulkBookInboxFiledVatQuestion(confirmed=confirmed, ask=self.ask, record=self.record)


async def book_asking(c: Core, *item_ids: str, filed_vat: Any, **fields: Any) -> Any:
  body: Any = {"item_ids": list(item_ids), "category": "expense_software", "vat_treatment": "standard_25", "notes": "Batch", **fields}
  return await bulk_book_matched_inbox_items(c.session, c.user.id, c.company, body, filed_vat=filed_vat)


def held(item_id: str) -> dict[str, Any]:
  return {"item_id": item_id, "reason": "filed_vat_period", "detail": WARNING["message_sv"], "warning": WARNING}


@pytest.mark.asyncio
async def test_holds_back_an_underlag_whose_booking_changes_a_filed_declaration_with_the_warning_and_books_nothing(world: Core) -> None:
  door = FiledVat(WARNING)
  item_id, tx_id = await bookable(world)

  result = await book_asking(world, item_id, filed_vat=door.question(confirmed=False))

  assert result == {"booked": [], "skipped": [held(item_id)]}
  assert world.created == []
  assert door.recorded == []
  # Asked about the booking this item would get, with the options it is booked with.
  ((asked_tx, input_, options),) = door.asked
  assert asked_tx == tx_id
  assert input_ == {"is_business": True, "category": "expense_software", "vat_treatment": "standard_25", "notes": "Batch"}
  assert options == {
    "on_booked": "refuse",
    "invoice_match_intercept": False,
    "without_review": True,
    "exclude": {"excludeTransactionIds": [], "excludeJournalEntryIds": []},
  }


@pytest.mark.asyncio
async def test_books_it_once_the_person_has_confirmed_and_records_the_booking_as_made_past_the_warning(world: Core) -> None:
  door = FiledVat(WARNING)
  item_id, tx_id = await bookable(world)

  result = await book_asking(world, item_id, filed_vat=door.question(confirmed=True))

  (je,) = world.journal_entry_ids
  assert result == {"booked": [{"item_id": item_id, "transaction_id": tx_id, "journal_entry_id": je}], "skipped": []}
  assert len(door.asked) == 1
  assert door.recorded == [(je, WARNING)]


@pytest.mark.asyncio
async def test_books_an_underlag_the_question_says_nothing_about_and_records_nothing(world: Core) -> None:
  door = FiledVat(None)
  item_id, _ = await bookable(world)

  result = await book_asking(world, item_id, filed_vat=door.question(confirmed=False))

  assert result["skipped"] == []
  assert len(result["booked"]) == 1
  assert door.recorded == []


@pytest.mark.asyncio
async def test_asks_only_when_asked_to_the_warned_underlag_comes_back_held_the_rest_is_not_booked_either(world: Core) -> None:
  i1, _ = await bookable(world)
  i2, tx2 = await bookable(world)
  door = FiledVat(lambda transaction_id: WARNING if transaction_id == tx2 else None)

  result = await book_asking(world, i1, i2, filed_vat=BulkBookInboxFiledVatAskOnly(ask=door.ask))

  assert result == {"booked": [], "skipped": [held(i2)]}
  assert len(door.asked) == 2
  assert world.created == []


@pytest.mark.asyncio
async def test_asks_about_a_later_underlag_with_the_batchs_earlier_bookings_left_out_of_its_duplicate_guard(world: Core) -> None:
  i1, tx1 = await bookable(world)
  i2, tx2 = await bookable(world)
  door = FiledVat(lambda transaction_id: WARNING if transaction_id == tx2 else None)

  result = await book_asking(world, i1, i2, filed_vat=door.question(confirmed=False))

  assert [b["item_id"] for b in result["booked"]] == [i1]
  assert [(s["item_id"], s["reason"]) for s in result["skipped"]] == [(i2, "filed_vat_period")]
  # The dry run of the second booking must not take the first, just booked, for a duplicate: it would be refused, and the
  # underlag booked unasked.
  assert door.asked[1][2]["exclude"] == {"excludeTransactionIds": [tx1], "excludeJournalEntryIds": world.journal_entry_ids}


@pytest.mark.asyncio
@box_per_item
async def test_asks_about_a_reverse_charge_in_the_box_the_underlags_own_seller_gives(world: Core) -> None:
  door = FiledVat(WARNING)
  item_id, tx_id = await bookable(world, extracted_data={"supplier": {"vatNumber": "DE123456789"}})

  await book_asking(world, item_id, filed_vat=door.question(confirmed=False), vat_treatment="reverse_charge")

  ((asked_tx, input_, _),) = door.asked
  assert asked_tx == tx_id
  assert (input_["vat_treatment"], input_.get("reverse_charge_kind")) == ("reverse_charge", "eu_services")


@pytest.mark.asyncio
async def test_keeps_booking_the_rest_of_the_batch_around_a_held_underlag(world: Core) -> None:
  i0, tx_held = await bookable(world)
  i1, _ = await bookable(world)
  door = FiledVat(lambda transaction_id: WARNING if transaction_id == tx_held else None)

  result = await book_asking(world, i0, i1, filed_vat=door.question(confirmed=False))

  assert [(s["item_id"], s["reason"]) for s in result["skipped"]] == [(i0, "filed_vat_period")]
  assert [b["item_id"] for b in result["booked"]] == [i1]
