"""Port of src/lib/transactions/__tests__/ingest.test.ts, part 1 (the insert boundary and the content-dedup layers):
ingest_transactions (api.transactions.ingest) against the migrated database. See ingest_world.py for how the TS's
queued mock maps onto stored rows; the matching, categorization, bank-route and FX cases are test_ingest_pipeline.py.

Where the TS served an unbooked-map row without an import_source (a row the real query never returns), the stored row
carries the feed the case names, the SAME feed as the batch unless the case is about a cross-channel pair, so only
the path under test can dedup it.
"""

from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from api.cash_accounts.service import CashAccountServiceError
from api.models.user import User
from api.tests.banking.ingest_world import IngestWorld, install, make_raw, statements
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company, user: User, monkeypatch: pytest.MonkeyPatch) -> IngestWorld:
  w = IngestWorld(session, company, user)
  install(w, monkeypatch)
  return w


# ── 1. Imports ──


async def test_imports_new_transactions_when_no_duplicate_exists(world: IngestWorld) -> None:
  raw = make_raw(amount=-100)
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  assert result["errors"] == 0
  assert len(result["transaction_ids"]) == 1
  assert (await world.row(result["transaction_ids"][0]))["external_id"] == raw["external_id"]


async def test_stamps_cash_account_id_on_the_insert_when_settlement_account_resolves(world: IngestWorld) -> None:
  ca = await world.cash("1931")
  async with statements(world.session) as seen:
    result = await world.ingest([make_raw(amount=-100)], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert any("FROM cash_accounts" in s for s in seen)
  [row] = await world.inserted(result)
  assert str(row["cash_account_id"]) == ca


async def test_turns_a_disabled_account_no_bank_connection_holds_back_on_before_binding_rows_to_it(world: IngestWorld) -> None:
  ca = await world.cash("1930", enabled=False)
  result = await world.ingest([make_raw(amount=-100)], {"settlementAccount": "1930"})
  assert result["imported"] == 1
  enabled = (await world.session.execute(text("SELECT enabled FROM cash_accounts WHERE id = CAST(:id AS uuid)"), {"id": ca})).scalar_one()
  assert enabled is True
  [row] = await world.inserted(result)
  assert str(row["cash_account_id"]) == ca


async def test_refuses_to_bind_rows_to_a_disabled_invoice_payee_instead_of_turning_it_back_on(world: IngestWorld) -> None:
  ca = await world.cash("1930", enabled=False, invoice_payee=True)
  with pytest.raises(CashAccountServiceError) as caught:
    await world.ingest([make_raw(amount=-100)], {"settlementAccount": "1930"})
  assert caught.value.code == "CASH_ACCOUNT_DISABLED_PAYEE"
  enabled = (await world.session.execute(text("SELECT enabled FROM cash_accounts WHERE id = CAST(:id AS uuid)"), {"id": ca})).scalar_one()
  assert enabled is False
  count = (await world.session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c"), {"c": world.company})).scalar_one()
  assert count == 0


async def test_does_not_touch_a_disabled_account_a_bank_connection_holds(world: IngestWorld) -> None:
  ca = await world.cash("1930", enabled=False, bank_connection_id=await world.connection())
  await world.ingest([make_raw(amount=-100)], {"settlementAccount": "1930"})
  enabled = (await world.session.execute(text("SELECT enabled FROM cash_accounts WHERE id = CAST(:id AS uuid)"), {"id": ca})).scalar_one()
  assert enabled is False


async def test_inserts_cash_account_id_null_when_no_settlement_account_is_given(world: IngestWorld) -> None:
  async with statements(world.session) as seen:
    result = await world.ingest([make_raw(amount=-100)])
  assert result["imported"] == 1
  assert not any("FROM cash_accounts" in s for s in seen)
  [row] = await world.inserted(result)
  assert row["cash_account_id"] is None


async def _bank_file_import(world: IngestWorld) -> str:
  import_id = uuid4()
  await world.session.execute(
    text("INSERT INTO bank_file_imports (id, user_id, company_id, filename, file_hash, file_format) VALUES (:id, :u, :c, 'export.csv', 'abc123', 'lunar')"),
    {"id": import_id, "u": world.user.id, "c": world.company},
  )
  return str(import_id)


async def test_stamps_bank_file_import_id_on_the_insert_when_bank_file_import_id_is_given(world: IngestWorld) -> None:
  import_id = await _bank_file_import(world)
  result = await world.ingest([make_raw(amount=-100)], {"bankFileImportId": import_id})
  assert result["imported"] == 1
  [row] = await world.inserted(result)
  assert str(row["bank_file_import_id"]) == import_id


async def test_inserts_bank_file_import_id_null_when_no_batch_id_is_given(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(amount=-100)])
  assert result["imported"] == 1
  [row] = await world.inserted(result)
  assert row["bank_file_import_id"] is None


# ── 1d. Transaction-method classification at the insert boundary ──


async def test_classifies_transaction_method_strips_the_channel_phrase_from_the_title_and_persists_the_raw_codes(world: IngestWorld) -> None:
  raw = make_raw(description="Vercel Jul Överföring via internet", bank_transaction_code="PMNT/ICDT", proprietary_bank_transaction_code="Överföring")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  [row] = await world.inserted(result)
  assert row["description"] == "Vercel Jul"
  assert row["original_description"] == "Vercel Jul Överföring via internet"
  assert row["transaction_method"] == "transfer"
  assert row["bank_transaction_code"] == "PMNT/ICDT"
  assert row["proprietary_bank_transaction_code"] == "Överföring"


async def test_treats_a_bank_connection_id_row_as_a_feed_even_without_import_source(world: IngestWorld) -> None:
  raw = make_raw(description="Vercel Jul Överföring via internet", bank_connection_id=await world.connection())
  del raw["import_source"]
  result = await world.ingest([raw])
  [row] = await world.inserted(result)
  assert row["transaction_method"] == "transfer"
  assert row["description"] == "Vercel Jul"
  assert row["original_description"] == "Vercel Jul Överföring via internet"


async def test_never_classifies_or_strips_user_created_sources_manual_mcp(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(description="Egen insättning", import_source="manual")])
  [row] = await world.inserted(result)
  assert row["description"] == "Egen insättning"
  assert row["original_description"] == "Egen insättning"
  assert row["transaction_method"] is None


async def test_leaves_the_title_untouched_and_method_null_when_nothing_classifies(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(description="Test transaction")])
  [row] = await world.inserted(result)
  assert row["description"] == "Test transaction"
  assert row["original_description"] == "Test transaction"
  assert row["transaction_method"] is None
  assert row["bank_transaction_code"] is None
  assert row["proprietary_bank_transaction_code"] is None


# ── 2. Duplicates ──


async def test_detects_duplicates_via_external_id(world: IngestWorld) -> None:
  raw = make_raw()
  await world.stored(external_id=raw["external_id"], tx_date="2023-01-01", amount=-1, original_description="Annat", import_source="test")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0
  assert result["transaction_ids"] == []


async def test_dedupes_csv_row_against_unbooked_enable_banking_row_with_matching_description(world: IngestWorld) -> None:
  await world.stored(amount=-250.0, description="ICA Maxi Solna", import_source="enable_banking")
  raw = make_raw(date="2024-06-15", amount=-250.0, description="ICA Maxi Solna", external_id="lunar_csvhash123", import_source="csv_lunar")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0
  assert result["transaction_ids"] == []


async def test_dedupes_against_a_stored_twin_served_on_the_second_page_more_than_1000_stored_rows(world: IngestWorld) -> None:
  # The TS's 1000 booked filler rows in other (date, öre) buckets ahead of the twin; a direct query has no page cap.
  je = uuid4()
  await world.session.execute(text("SET LOCAL session_replication_role = replica"))
  await world.session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, original_description, amount, import_source, journal_entry_id, currency)
      SELECT gen_random_uuid(), :u, :c, DATE '2024-06-01', 'Filler ' || i, 'Filler ' || i, -(i + 1), 'csv_lunar', :je, NULL
      FROM generate_series(0, 999) AS i
    """),
    {"u": world.user.id, "c": world.company, "je": je},
  )
  await world.session.execute(text("SET LOCAL session_replication_role = origin"))
  await world.stored(booked=True, amount=-250.0, original_description="ICA Maxi Solna", description="ICA Maxi Solna", import_source="csv_lunar")
  raw = make_raw(date="2024-06-15", amount=-250.0, description="ICA Maxi Solna", external_id="lunar_csvhash_page2", import_source="csv_lunar")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_dedupes_against_the_original_bank_description_even_after_the_stored_title_was_edited(world: IngestWorld) -> None:
  await world.stored(amount=-250.0, original_description="ICA Maxi Solna", description="Mataffär (egen rubrik)", import_source="csv_lunar")
  raw = make_raw(date="2024-06-15", amount=-250.0, description="ICA Maxi Solna", external_id="lunar_csvhash999", import_source="csv_lunar")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_dedupes_legacy_unknown_rows_by_normalizing_both_the_stored_and_incoming_keys(world: IngestWorld) -> None:
  await world.stored(amount=-250.0, original_description="Unknown", description="Unknown", import_source="csv_lunar")
  raw = make_raw(date="2024-06-15", amount=-250.0, description="Unknown", external_id="lunar_csvhashU", import_source="csv_lunar")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_does_not_dedupe_a_same_channel_row_when_the_description_differs(world: IngestWorld) -> None:
  await world.stored(amount=-250.0, original_description="ICA Maxi Solna", description="ICA Maxi Solna", import_source="csv_lunar")
  raw = make_raw(date="2024-06-15", amount=-250.0, description="Coop Stockholm", external_id="csv_lunar_456", import_source="csv_lunar")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  [row] = await world.inserted(result)
  assert row["external_id"] == "csv_lunar_456"


async def test_dedupes_a_cross_channel_mirror_csv_vs_psd2_even_when_descriptions_do_not_bridge(world: IngestWorld) -> None:
  await world.stored(tx_date="2025-10-23", amount=-941, original_description="506401841738056", description="506401841738056", import_source="enable_banking")
  raw = make_raw(date="2025-10-23", amount=-941, description="Fortnox Finans AB", external_id="nordea_business_abc123", import_source="csv_nordea_business")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_does_not_text_independently_dedupe_an_asymmetric_cross_channel_bucket(world: IngestWorld) -> None:
  await world.stored(tx_date="2025-10-23", amount=-500, original_description="A107 RAMBER", description="A107 RAMBER", import_source="enable_banking")
  rows = [
    make_raw(date="2025-10-23", amount=-500, description="Betalning A", external_id="nordea_business_a", import_source="csv_nordea_business"),
    make_raw(date="2025-10-23", amount=-500, description="Betalning B", external_id="nordea_business_b", import_source="csv_nordea_business"),
  ]
  result = await world.ingest(rows)
  assert result["imported"] == 2
  assert result["duplicates"] == 0


async def test_respects_the_cash_account_guard_on_the_cross_channel_mirror_path(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2025-10-23", amount=-941, original_description="506401841738056", description="506401841738056", import_source="enable_banking",
    cash_account_id=uuid4(),
  )  # fmt: skip
  await world.cash("1931")
  raw = make_raw(date="2025-10-23", amount=-941, description="Fortnox Finans AB", external_id="nordea_business_xyz", import_source="csv_nordea_business")
  result = await world.ingest([raw], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert result["duplicates"] == 0


# ── 2c-currency. Every match path refuses to consume across currencies ──


async def test_does_not_text_bridge_dedupe_across_currencies_250_eur_vs_stored_250_sek_identical_titles(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2026-07-13", amount=-250.0, original_description="STRIPE PAYMENT", description="STRIPE PAYMENT", import_source="enable_banking", currency="SEK"
  )
  raw = make_raw(
    date="2026-07-13", amount=-250.0, currency="EUR", description="STRIPE PAYMENT", external_id="eb_EU00_2026-07-13_-25000_0", import_source="enable_banking"
  )
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  [row] = await world.inserted(result)
  assert row["external_id"] == raw["external_id"]


async def test_does_not_cross_channel_mirror_dedupe_across_currencies_csv_eur_vs_stored_psd2_sek(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2026-07-13", amount=-941, original_description="506401841738056", description="506401841738056", import_source="enable_banking", currency="SEK"
  )
  raw = make_raw(
    date="2026-07-13", amount=-941, currency="EUR", description="Fortnox Finans AB", external_id="nordea_business_eur1", import_source="csv_nordea_business"
  )
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0


async def test_still_dedupes_a_genuine_same_currency_re_import_control_for_the_currency_guard(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2026-07-13", amount=-250.0, original_description="STRIPE PAYMENT", description="STRIPE PAYMENT", import_source="enable_banking", currency="SEK"
  )
  raw = make_raw(
    date="2026-07-13", amount=-250.0, currency="SEK", description="STRIPE PAYMENT", external_id="eb_SE00_2026-07-13_-25000_0", import_source="enable_banking"
  )
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_still_dedupes_against_a_stored_row_that_carries_no_currency_legacy_rows_unchanged(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2026-07-13", amount=-250.0, original_description="STRIPE PAYMENT", description="STRIPE PAYMENT", import_source="enable_banking", currency=None
  )
  raw = make_raw(
    date="2026-07-13", amount=-250.0, currency="EUR", description="STRIPE PAYMENT", external_id="eb_EU00_2026-07-13_-25000_9", import_source="enable_banking"
  )
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


# ── 2c-hand. Booked-hand-entered mirror ──


async def test_dedupes_an_incoming_feed_row_against_a_booked_hand_entered_mcp_twin_whose_title_does_not_bridge(world: IngestWorld) -> None:
  title = "Wise Business engångsavgift kontoöppning"
  await world.stored(booked=True, tx_date="2026-06-24", amount=-520, original_description=title, description=title, import_source="mcp", currency="SEK")
  raw = make_raw(
    date="2026-06-24",
    amount=-520,
    description="PLAN_ORDER_CHECKOUT-invoice-11111 Account fee",
    external_id="eb_SE00_2026-06-24_-52000_0",
    import_source="enable_banking",
  )
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_never_consumes_an_unbooked_hand_entered_row_staged_intent_is_not_ledger_evidence(world: IngestWorld) -> None:
  # The unbooked map's query excludes manual/mcp at the database level: the stored row is never a candidate.
  title = "Wise Business engångsavgift kontoöppning"
  await world.stored(tx_date="2026-06-24", amount=-520, original_description=title, description=title, import_source="mcp", currency="SEK")
  raw = make_raw(
    date="2026-06-24",
    amount=-520,
    description="PLAN_ORDER_CHECKOUT-invoice-11111 Account fee",
    external_id="eb_SE00_2026-06-24_-52000_0",
    import_source="enable_banking",
  )
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0


async def test_does_not_hand_entered_dedupe_an_asymmetric_bucket_two_incoming_vs_one_booked_mcp_row(world: IngestWorld) -> None:
  title = "Betalning till leverantör"
  await world.stored(booked=True, tx_date="2026-06-24", amount=-520, original_description=title, description=title, import_source="mcp", currency="SEK")
  rows = [
    make_raw(date="2026-06-24", amount=-520, description="TRANSFER-1 Payment", external_id="eb_a", import_source="enable_banking"),
    make_raw(date="2026-06-24", amount=-520, description="TRANSFER-2 Payment", external_id="eb_b", import_source="enable_banking"),
  ]
  result = await world.ingest(rows)
  assert result["imported"] == 2
  assert result["duplicates"] == 0


async def test_does_not_hand_entered_dedupe_across_currencies_sek_manual_row_vs_usd_feed_row(world: IngestWorld) -> None:
  title = "Kundinbetalning bankgiro"
  await world.stored(booked=True, tx_date="2026-07-13", amount=2500, original_description=title, description=title, import_source="mcp", currency="SEK")
  raw = make_raw(
    date="2026-07-13",
    amount=2500,
    currency="USD",
    description="TRANSFER-9 Facilitation",
    external_id="eb_US00_2026-07-13_250000_0",
    import_source="enable_banking",
  )
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  assert world.called("get_best_invoice_match")  # the income path still runs


async def test_respects_the_cash_account_guard_on_the_booked_hand_entered_mirror_path(world: IngestWorld) -> None:
  await world.stored(
    booked=True, tx_date="2026-06-24", amount=-520, original_description="Egen insättning", description="Egen insättning", import_source="mcp",
    cash_account_id=uuid4(), currency="SEK",
  )  # fmt: skip
  await world.cash("1931")
  raw = make_raw(date="2026-06-24", amount=-520, description="TRANSFER-5 Payment", external_id="eb_acctB_2026-06-24_-52000_0", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert result["duplicates"] == 0


async def test_stamps_the_batch_cash_account_onto_a_consumed_null_account_hand_row_one_consume_ever_adoption(world: IngestWorld) -> None:
  hand = await world.stored(
    ledger="1930", tx_date="2026-06-24", amount=-520, original_description="Egen insättning", description="Egen insättning", import_source="manual",
    currency="SEK",
  )  # fmt: skip
  acct_a = await world.cash("1930")
  raw = make_raw(date="2026-06-24", amount=-520, description="TRANSFER-5 Payment", external_id="eb_acctA_2026-06-24_-52000_0", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1930"})
  assert result["duplicates"] == 1
  assert result["imported"] == 0
  # The hand row is now bound to account A, so it can never consume a feed row on another account in a later sync.
  assert str((await world.row(hand))["cash_account_id"]) == acct_a


async def test_does_not_let_a_layer_1_duplicate_inflate_the_hand_mirror_symmetry_count(world: IngestWorld) -> None:
  await world.stored(
    booked=True, tx_date="2026-06-24", amount=-520, original_description="Hyra lokal", description="Hyra lokal", import_source="mcp", currency="SEK"
  )
  await world.stored(
    booked=True, tx_date="2026-06-24", amount=-520, original_description="Egen insättning", description="Egen insättning", import_source="mcp", currency="SEK"
  )
  # R0's id is already stored (Layer 1 kills it), on a row outside the batch's buckets.
  await world.stored(tx_date="2026-06-01", amount=-1, original_description="Annat", import_source="enable_banking", external_id="eb_stored_0")
  rows = [
    make_raw(date="2026-06-24", amount=-520, description="TRANSFER-1 Pay", external_id="eb_stored_0", import_source="enable_banking"),
    make_raw(date="2026-06-24", amount=-520, description="TRANSFER-2 Pay", external_id="eb_new_1", import_source="enable_banking"),
  ]
  result = await world.ingest(rows)
  assert result["duplicates"] == 1  # R0 via Layer 1 only
  assert result["imported"] == 1  # R1 inserted, no hand row consumed


async def test_excludes_account_incompatible_hand_rows_from_the_symmetry_count_no_mirror_flip(world: IngestWorld) -> None:
  m1 = await world.stored(
    ledger="1931", tx_date="2026-06-24", amount=-10000, original_description="Hyra avtal 12", description="Hyra avtal 12", import_source="mcp", currency="SEK"
  )
  await world.stored(
    booked=True, tx_date="2026-06-24", amount=-10000, original_description="Hyra avtal 12", description="Hyra avtal 12", import_source="mcp",
    cash_account_id=uuid4(), currency="SEK",
  )  # fmt: skip
  acct_b = await world.cash("1931")
  rows = [
    make_raw(date="2026-06-24", amount=-10000, description="TRANSFER-7 Pay", external_id="eb_r1", import_source="enable_banking"),
    make_raw(date="2026-06-24", amount=-10000, description="Hyra avtal 12 betalning juni", external_id="eb_r2", import_source="enable_banking"),
  ]
  result = await world.ingest(rows, {"settlementAccount": "1931"})
  assert result["imported"] == 1  # R1 kept (genuinely new)
  assert result["duplicates"] == 1  # R2 text-bridged M1
  # The text-bridge consumption also binds M1 to account B.
  assert str((await world.row(m1))["cash_account_id"]) == acct_b


# ── 2c-shadow. Same-feed scope drift: measured, never acted on ──


async def test_shadow_flags_a_same_feed_scope_drift_re_import_but_still_imports_it_no_behavior_change(world: IngestWorld) -> None:
  connection = await world.connection()
  ca = await world.cash("1930")
  await world.stored(
    original_description="LOAN PAYMENT 19", description="LOAN PAYMENT 19", import_source="enable_banking", bank_connection_id=connection,
    cash_account_id=ca, external_id="eb_SE_OLD_2024-06-15_-25000_0",
  )  # fmt: skip
  raw = make_raw(
    date="2024-06-15", amount=-250, description="TELENOR SVERIGE", external_id="eb_SE_NEW_2024-06-15_-25000_0", import_source="enable_banking",
    bank_connection_id=connection,
  )  # fmt: skip
  result = await world.ingest([raw], {"settlementAccount": "1930"})
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  assert result["shadow_scope_drift_candidates"] == 1


async def test_does_not_shadow_flag_an_asymmetric_same_feed_bucket_counts_differ(world: IngestWorld) -> None:
  await world.stored(original_description="OCR 9988", description="OCR 9988", import_source="enable_banking", external_id="eb_OLD_x")
  rows = [
    make_raw(date="2024-06-15", amount=-250, description="BETALNING A", external_id="eb_NEW_a", import_source="enable_banking"),
    make_raw(date="2024-06-15", amount=-250, description="BETALNING B", external_id="eb_NEW_b", import_source="enable_banking"),
  ]
  result = await world.ingest(rows)
  assert result["imported"] == 2
  assert result["duplicates"] == 0
  assert result["shadow_scope_drift_candidates"] == 0


async def test_does_not_shadow_flag_when_the_stored_twin_is_on_a_different_known_cash_account(world: IngestWorld) -> None:
  await world.stored(original_description="OCR", description="OCR", import_source="enable_banking", cash_account_id=uuid4(), external_id="eb_OLD_acctA")
  await world.cash("1931")
  raw = make_raw(date="2024-06-15", amount=-250, description="TELENOR", external_id="eb_NEW_acctB", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert result["shadow_scope_drift_candidates"] == 0


async def test_does_not_shadow_flag_a_genuinely_new_row_when_the_stored_sibling_id_re_arrives_not_drift(world: IngestWorld) -> None:
  await world.stored(original_description="COFFEE STARBUCKS", description="COFFEE STARBUCKS", import_source="enable_banking", external_id="eb_X_0")
  rows = [
    make_raw(date="2024-06-15", amount=-250, description="COFFEE STARBUCKS", external_id="eb_X_0", import_source="enable_banking"),
    make_raw(date="2024-06-15", amount=-250, description="LUNCH RESTAURANG", external_id="eb_X_1", import_source="enable_banking"),
  ]
  result = await world.ingest(rows)
  assert result["duplicates"] == 1  # eb_X_0 deduped by Layer 1
  assert result["imported"] == 1  # eb_X_1 (genuine new) imported
  assert result["shadow_scope_drift_candidates"] == 0  # and NOT shadow-flagged


# ── 2d-2f. Description drift, order independence, counting ──


async def test_dedupes_an_enriched_re_import_whose_description_extends_the_stored_original(world: IngestWorld) -> None:
  await world.stored(tx_date="2026-04-07", amount=-11231, original_description="KAFFE", description="KAFFE", import_source="enable_banking")
  raw = make_raw(
    date="2026-04-07", amount=-11231, description="KAFFE              BG 0000000000 Bg-bet. via internet", external_id="eb_SE00_2026-04-07_-1123100_0",
    import_source="enable_banking",
  )  # fmt: skip
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


@pytest.mark.parametrize("order", [["Lunch", "Coffee"], ["Coffee", "Lunch"]], ids=["new-first", "dup-first"])
async def test_keeps_the_distinct_row_and_dedupes_the_bridging_twin(world: IngestWorld, order: list[str]) -> None:
  await world.stored(tx_date="2026-04-07", amount=-250, original_description="Coffee", description="Coffee", import_source="enable_banking")
  rows = [make_raw(date="2026-04-07", amount=-250, description=desc, external_id=f"csv_{desc}_{i}", import_source="csv_lunar") for i, desc in enumerate(order)]
  result = await world.ingest(rows)
  assert result["imported"] == 1  # "Lunch" kept
  assert result["duplicates"] == 1  # "Coffee" deduped
  [row] = await world.inserted(result)
  assert row["description"] == "Lunch"


async def test_dedupes_exactly_as_many_incoming_rows_as_there_are_stored_twins_counting(world: IngestWorld) -> None:
  for _ in range(2):
    await world.stored(tx_date="2026-04-07", amount=-100, original_description="ICA", description="ICA", import_source="csv_lunar")
  rows = [make_raw(date="2026-04-07", amount=-100, description=f"ICA Kortköp {n}", external_id=f"csv_ica_{n}", import_source="csv_lunar") for n in (1, 2, 3)]
  result = await world.ingest(rows)
  assert result["duplicates"] == 2
  assert result["imported"] == 1
  [row] = await world.inserted(result)
  assert row["original_description"] == "ICA Kortköp 3"


def _id(n: int) -> str:
  return f"eb_SE47_2026-09-21_20000_{n}"


async def test_imports_a_late_booked_same_day_same_amount_payment_instead_of_dropping_it(world: IngestWorld) -> None:
  await world.stored(
    booked=True, tx_date="2026-09-21", amount="200.00", original_description="12305999102631", import_source="enable_banking", external_id=_id(0)
  )
  await world.stored(
    booked=True, tx_date="2026-09-21", amount="200.00", original_description="12305999102621", import_source="enable_banking", external_id=_id(1)
  )
  rows = [
    make_raw(date="2026-09-21", amount=200, description=d, external_id=_id(n), import_source="enable_banking")
    for n, d in ((0, "12305999102631"), (1, "12305999102641"), (2, "12305999102621"))
  ]
  result = await world.ingest(rows)
  assert result["duplicates"] == 2
  assert result["imported"] == 1
  [row] = await world.inserted(result)
  assert row["external_id"] == _id(2)
  assert row["original_description"] == "12305999102641"


async def test_consumes_an_id_matched_stored_row_even_when_the_incoming_date_drifted_to_another_bucket(world: IngestWorld) -> None:
  await world.stored(booked=True, tx_date="2026-04-07", amount=-100, original_description="ICA", import_source="camt053", external_id="camt053_REF1")
  rows = [
    make_raw(date="2026-04-08", amount=-100, description="ICA", external_id="camt053_REF1", import_source="camt053"),
    make_raw(date="2026-04-07", amount=-100, description="ICA", external_id="camt053_REF2", import_source="camt053"),
  ]
  result = await world.ingest(rows)
  assert result["duplicates"] == 1
  assert result["imported"] == 1


async def test_reserves_an_id_matched_stored_row_even_when_a_new_bridging_row_comes_first_in_the_batch(world: IngestWorld) -> None:
  await world.stored(booked=True, tx_date="2026-04-07", amount=-100, original_description="ICA", import_source="camt053", external_id="camt053_REF1")
  rows = [
    make_raw(date="2026-04-07", amount=-100, description="ICA", external_id="camt053_REF2", import_source="camt053"),
    make_raw(date="2026-04-07", amount=-100, description="ICA", external_id="camt053_REF1", import_source="camt053"),
  ]
  result = await world.ingest(rows)
  assert result["duplicates"] == 1
  assert result["imported"] == 1


async def test_imports_a_late_identical_description_twin_that_an_id_match_already_accounted_for(world: IngestWorld) -> None:
  def sid(n: int) -> str:
    return f"eb_SE47_2026-09-21_-5000_{n}"

  await world.stored(booked=True, tx_date="2026-09-21", amount=-50, original_description="Swish", import_source="enable_banking", external_id=sid(0))
  rows = [make_raw(date="2026-09-21", amount=-50, description="Swish", external_id=sid(n), import_source="enable_banking") for n in (0, 1)]
  result = await world.ingest(rows)
  assert result["duplicates"] == 1
  assert result["imported"] == 1


# ── 2g. Cross-account guard ──


async def test_does_not_dedupe_a_bridging_twin_that_settled_on_a_different_cash_account(world: IngestWorld) -> None:
  await world.stored(
    tx_date="2026-04-07", amount=-250, original_description="Avgift", description="Avgift", cash_account_id=uuid4(), import_source="enable_banking"
  )
  await world.cash("1931")
  raw = make_raw(date="2026-04-07", amount=-250, description="Avgift", external_id="eb_acctB_2026-04-07_-25000_0", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  [row] = await world.inserted(result)
  assert row["external_id"] == raw["external_id"]


async def test_dedupes_a_bridging_twin_on_the_same_cash_account(world: IngestWorld) -> None:
  acct_a = await world.cash("1930")
  await world.stored(
    tx_date="2026-04-07", amount=-250, original_description="Avgift", description="Avgift", cash_account_id=acct_a, import_source="enable_banking"
  )
  raw = make_raw(date="2026-04-07", amount=-250, description="Avgift", external_id="eb_acctA_2026-04-07_-25000_99", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1930"})
  assert result["duplicates"] == 1
  assert result["imported"] == 0


# ── 2h-shadow. Date drift: measured, never acted on ──


async def test_shadow_flags_an_eb_eb_twin_one_day_apart_with_a_bridging_description_but_still_imports_it(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
  world.widen(monkeypatch, "2024-06-15")
  connection = await world.connection()
  ca = await world.cash("1930")
  await world.stored(
    tx_date="2024-06-15", amount=-1500, original_description="Hotel expense", description="Hotel expense", import_source="enable_banking",
    bank_connection_id=connection, cash_account_id=ca, external_id="eb_SE_2024-06-15_-150000_0",
  )  # fmt: skip
  raw = make_raw(date="2024-06-16", amount=-1500, description="Hotel expense", external_id="eb_SE_2024-06-16_-150000_0", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1930"})
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  assert result["shadow_date_drift_candidates"] == 1
  assert result["shadow_scope_drift_candidates"] == 0


async def test_shadow_flags_a_csv_eb_twin_one_day_apart_via_cross_channel_symmetry_when_descriptions_do_not_bridge(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
  world.widen(monkeypatch, "2024-06-16")
  await world.stored(
    tx_date="2024-06-16", amount=-2500, original_description="Reimbursement", description="Reimbursement", import_source="enable_banking",
    bank_connection_id=await world.connection(), external_id="eb_SE_2024-06-16_-250000_0",
  )  # fmt: skip
  raw = make_raw(date="2024-06-15", amount=-2500, description="Nordea", external_id="nordea_business_csvhash", import_source="csv_nordea_business")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0
  assert result["shadow_date_drift_candidates"] == 1


async def test_does_not_shadow_flag_a_date_drift_twin_on_a_different_known_cash_account(world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  world.widen(monkeypatch, "2024-06-15")
  await world.stored(
    tx_date="2024-06-15", original_description="Hotel expense", description="Hotel expense", import_source="enable_banking", cash_account_id=uuid4(),
    external_id="eb_acctA_2024-06-15_-25000_0",
  )  # fmt: skip
  await world.cash("1931")
  raw = make_raw(date="2024-06-16", amount=-250, description="Hotel expense", external_id="eb_acctB_2024-06-16_-25000_0", import_source="enable_banking")
  result = await world.ingest([raw], {"settlementAccount": "1931"})
  assert result["imported"] == 1
  assert result["shadow_date_drift_candidates"] == 0


async def test_does_not_shadow_flag_a_twin_two_days_away_outside_the_window(world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  world.widen(monkeypatch, "2024-06-15")
  await world.stored(
    tx_date="2024-06-15",
    original_description="Hotel expense",
    description="Hotel expense",
    import_source="enable_banking",
    external_id="eb_2024-06-15_-25000_0",
  )
  raw = make_raw(date="2024-06-17", amount=-250, description="Hotel expense", external_id="eb_2024-06-17_-25000_0", import_source="enable_banking")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["shadow_date_drift_candidates"] == 0


async def test_does_not_shadow_flag_two_genuinely_distinct_same_amount_rows_a_day_apart_non_bridging_same_feed(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
  world.widen(monkeypatch, "2024-06-15")
  await world.stored(
    tx_date="2024-06-15",
    original_description="COFFEE STARBUCKS",
    description="COFFEE STARBUCKS",
    import_source="enable_banking",
    external_id="eb_2024-06-15_-25000_0",
  )
  raw = make_raw(date="2024-06-16", amount=-250, description="LUNCH RESTAURANG", external_id="eb_2024-06-16_-25000_0", import_source="enable_banking")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["shadow_date_drift_candidates"] == 0


async def test_does_not_double_count_an_exact_date_layer_2_dedupe_is_not_also_a_date_drift_candidate(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
  world.widen(monkeypatch, "2024-06-16")
  await world.stored(tx_date="2024-06-15", original_description="KAFFE", description="KAFFE", import_source="enable_banking", external_id="eb_old_0615")
  await world.stored(tx_date="2024-06-16", original_description="KAFFE", description="KAFFE", import_source="enable_banking", external_id="eb_old_0616")
  raw = make_raw(date="2024-06-15", amount=-250, description="KAFFE", external_id="eb_new_2024-06-15_-25000_0", import_source="enable_banking")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0
  assert result["shadow_date_drift_candidates"] == 0


async def test_never_lets_the_date_drift_measurement_break_an_import_malformed_date_is_fail_safe(world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  # The TS's mocked insert accepted the malformed date; Postgres refuses 'not-a-date' for a date column, so the
  # pipeline is observed up to the insert: the measurement must not throw, and the row reaches the insert.
  from api.transactions import ingest

  reached: list[str] = []
  real = ingest._insert_transaction

  async def insert(session: AsyncSession, payload: dict) -> dict:
    reached.append(payload["date"])
    return await real(session, {**payload, "date": "2024-06-15"})

  monkeypatch.setattr(ingest, "_insert_transaction", insert)
  raw = make_raw(date="not-a-date", amount=-250, description="Hotel expense", external_id="eb_bad_date_0", import_source="enable_banking")
  result = await world.ingest([raw])
  assert reached == ["not-a-date"]
  assert result["imported"] == 1
  assert result["shadow_date_drift_candidates"] == 0


# ── Twin cash accounts: the account guard compares the physical account, not the row id ──

IBAN = "SE4550000000058398257466"


async def _stored_on_a(world: IngestWorld, acct_a: str, **overrides) -> None:
  values = {
    "booked": True,
    "tx_date": "2026-06-24",
    "amount": -520,
    "original_description": "Hotel expense",
    "description": "Hotel expense",
    "import_source": "enable_banking",
    "bank_connection_id": await world.connection(),
    "cash_account_id": acct_a,
    "currency": "SEK",
    "external_id": "old_format_id",
    **overrides,
  }
  await world.stored(**values)


def _incoming_on_b(**overrides) -> dict:
  return make_raw(
    **{
      "date": "2026-06-24",
      "amount": -520,
      "description": "Hotel expense",
      "external_id": "eb_acctB_2026-06-24_-52000_0",
      "import_source": "enable_banking",
      **overrides,
    }
  )


class TestAccountGuardAcrossTwinCashAccounts:
  async def test_dedups_an_incoming_row_against_a_stored_row_on_the_iban_twin(self, world: IngestWorld) -> None:
    acct_a = await world.cash("1930", IBAN)
    await world.cash("1931", IBAN)
    await _stored_on_a(world, acct_a)
    result = await world.ingest([_incoming_on_b()], {"settlementAccount": "1931"})
    assert result["duplicates"] == 1
    assert result["imported"] == 0

  async def test_keeps_counting_semantics_one_stored_twin_row_consumes_exactly_one_incoming_row(self, world: IngestWorld) -> None:
    acct_a = await world.cash("1930", IBAN)
    await world.cash("1931", IBAN)
    await _stored_on_a(world, acct_a)
    result = await world.ingest([_incoming_on_b(external_id="eb_acctB_0"), _incoming_on_b(external_id="eb_acctB_1")], {"settlementAccount": "1931"})
    assert result["duplicates"] == 1
    assert result["imported"] == 1

  @pytest.mark.parametrize(
    ("iban", "currency"),
    [("SE3550000000054910000003", "SEK"), (None, "SEK"), (IBAN, "EUR")],
    ids=["a different IBAN", "no IBAN (manual, CSV or kassa row)", "the same IBAN in another currency"],
  )
  async def test_still_imports_when_the_stored_row_sits_on_a_row_with(self, world: IngestWorld, iban: str | None, currency: str) -> None:
    acct_a = await world.cash("1930", iban, currency)
    await world.cash("1931", IBAN)
    # currency null on the stored row so only the ACCOUNT guard can reject.
    await _stored_on_a(world, acct_a, currency=None)
    result = await world.ingest([_incoming_on_b()], {"settlementAccount": "1931"})
    assert result["duplicates"] == 0
    assert result["imported"] == 1

  async def test_does_not_match_two_rows_that_both_lack_an_iban(self, world: IngestWorld) -> None:
    acct_a = await world.cash("1930", None)
    await world.cash("1931", None)
    await _stored_on_a(world, acct_a, currency=None)
    result = await world.ingest([_incoming_on_b()], {"settlementAccount": "1931"})
    assert result["duplicates"] == 0
    assert result["imported"] == 1

  async def test_shadow_flags_a_date_drift_twin_stored_on_the_iban_twin(self, world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    world.widen(monkeypatch, "2026-06-24")
    acct_a = await world.cash("1930", IBAN)
    await world.cash("1931", IBAN)
    await _stored_on_a(world, acct_a, booked=False)  # unbooked: one day earlier, on twin A
    result = await world.ingest([_incoming_on_b(date="2026-06-25")], {"settlementAccount": "1931"})
    assert result["imported"] == 1
    assert result["shadow_date_drift_candidates"] == 1


# ── Content dedup against booked rows (cross-source duplicates) ──


async def test_skips_transactions_that_match_already_booked_ones_by_date_amount_description(world: IngestWorld) -> None:
  raw = make_raw(external_id="psd2_conn123_tx456", date="2024-06-15", amount=-250)
  await world.stored(booked=True, amount=-250, description=raw["description"])
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_imports_transactions_when_booked_ones_have_different_amounts(world: IngestWorld) -> None:
  raw = make_raw(external_id="psd2_conn123_tx789", date="2024-06-15", amount=-300)
  await world.stored(booked=True, amount=-250, description=raw["description"])
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["duplicates"] == 0


async def test_bridges_the_external_id_scheme_change_a_booked_old_scheme_eb_row_is_caught_by_content_dedup_on_re_sync(world: IngestWorld) -> None:
  await world.stored(booked=True, amount=-250, description="ICA Maxi Solna")
  raw = make_raw(external_id="eb_SE123_2024-06-15_-25000_0", date="2024-06-15", amount=-250, description="ICA Maxi Solna", import_source="enable_banking")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_dedupes_against_a_booked_row_whose_amount_is_a_numeric_string_not_a_number(world: IngestWorld) -> None:
  # Postgres hands the numeric back as -250.00 (a Decimal); the incoming amount is the JS number -250.
  await world.stored(booked=True, amount=Decimal("-250.00"), description="ICA Maxi Solna")
  raw = make_raw(external_id="eb_acc_2024-06-15_-25000_0", date="2024-06-15", amount=-250, description="ICA Maxi Solna")
  result = await world.ingest([raw])
  assert result["duplicates"] == 1
  assert result["imported"] == 0


async def test_handles_multiple_booked_transactions_with_same_date_amount_correctly(world: IngestWorld) -> None:
  rows = [make_raw(external_id=f"psd2_{x}", date="2024-06-15", amount=-100) for x in "abc"]
  for _ in range(2):
    await world.stored(booked=True, amount=-100, description=rows[0]["description"])
  result = await world.ingest(rows)
  assert result["duplicates"] == 2
  assert result["imported"] == 1
