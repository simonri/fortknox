"""Port of src/lib/transactions/__tests__/ingest.test.ts, part 2 (refused inserts, matching suggestions,
auto-categorization, totals, rawInsertOnly, the checked bank-route boundary, exchange rates, a refused map read):
ingest_transactions (api.transactions.ingest) against the migrated database (see ingest_world.py). Part 1 is
test_ingest_lib.py, part 3 (payment orders, the Open Payments re-read and the Bankgirot split) test_ingest_reread_and_split.py.

The open invoices are scored one pool a batch.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_document
from api.tests.banking.ingest_world import (
  Bag,
  IngestWorld,
  failing_statement,
  install,
  make_mapping_result,
  make_raw,
  refuse_insert,
  spy_plain_insert,
  statements,
)
from api.tests.banking.match_fakes import insert_invoice, insert_supplier_invoice
from api.tests.fixtures.full_raw_transaction import full_raw_transaction
from api.tests.fixtures.pg import insert_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company, user: User, monkeypatch: pytest.MonkeyPatch) -> IngestWorld:
  w = IngestWorld(session, company, user)
  install(w, monkeypatch)
  return w


# ── The checked bank adoption boundary ──


@pytest.mark.parametrize("rejected", [False, True], ids=["acknowledged", "rejected"])
async def test_uses_the_checked_bank_adoption_boundary_and_fails_the_batch_on_rejection(world: IngestWorld, rejected: bool) -> None:
  route = await world.bank_route("1930")
  manual = await world.stored(
    ledger="1930", tx_date="2026-01-02", amount=-25, original_description="Manual payment", description="Manual payment", import_source="manual",
    currency="SEK",
  )  # fmt: skip
  raw = make_raw(date="2026-01-02", amount=-25, description="Manual payment", bank_connection_id=route["connectionId"], import_source="enable_banking")
  options = {"rawInsertOnly": True, "settlementAccount": "1930", "bankRoute": {**route, "token": "stale"} if rejected else route}
  if rejected:
    with pytest.raises(RuntimeError, match="Bank transaction adoption failed"):
      await world.ingest([raw], options)
    assert (await world.row(manual))["cash_account_id"] is None
  else:
    result = await world.ingest([raw], options)
    assert result["imported"] == 0
    assert result["duplicates"] == 1
    # Bound through bind_bank_transaction (the route's cash account), never by the plain stamp.
    assert str((await world.row(manual))["cash_account_id"]) == route["cashAccountId"]


# ── 3. Refused inserts ──


async def test_counts_errors_when_insert_fails(world: IngestWorld) -> None:
  async with refuse_insert(world.session, "DB constraint violation"):
    result = await world.ingest([make_raw()])
  assert result["errors"] == 1
  assert result["imported"] == 0
  assert result["transaction_ids"] == []


# ── 4. Matching suggestions ──


async def _open_invoice(world: IngestWorld) -> Bag:
  return Bag(id=str(await insert_invoice(world.session, world.company, world.user.id, total=5000)))


async def test_auto_matches_invoices_for_income_transactions(world: IngestWorld) -> None:
  world.invoice_match = {"invoice": await _open_invoice(world), "confidence": 0.95, "matchReason": "OCR reference match"}
  result = await world.ingest([make_raw(amount=5000, description="Payment received")])
  assert result["auto_matched_invoices"] == 1


async def test_scores_an_income_row_against_the_batchs_open_invoice_pool(world: IngestWorld) -> None:
  """The pool half of 'auto-matches invoices for income transactions'."""
  world.invoice_match = {"invoice": await _open_invoice(world), "confidence": 0.95, "matchReason": "OCR reference match"}
  result = await world.ingest([make_raw(amount=5000, description="Payment received")])
  assert world.called("load_invoice_match_pool") == [(world.company,)]
  [(tx, pool, min_confidence)] = world.called("best_invoice_match")
  assert tx["id"] == result["transaction_ids"][0]
  assert pool == {"invoices": []}
  assert float(min_confidence) == 0.50


async def test_reads_the_open_invoices_once_for_a_batch_not_once_per_income_row(world: IngestWorld) -> None:
  pool = world.invoice_pools[0]
  result = await world.ingest(
    [
      make_raw(amount=1000, description="Inbetalning ett"),
      make_raw(amount=-50, description="Avgift"),
      make_raw(amount=2000, description="Inbetalning två"),
      make_raw(amount=3000, description="Inbetalning tre"),
    ]
  )
  assert result["imported"] == 4
  assert len(world.called("load_invoice_match_pool")) == 1
  # Every income row is scored, each against the one pool.
  assert [call[1] is pool for call in world.called("best_invoice_match")] == [True, True, True]


async def test_reads_the_open_invoices_again_on_the_next_income_row_when_a_read_fails(world: IngestWorld) -> None:
  world.invoice_pools = [RuntimeError("Network error"), Bag(invoices=[])]
  result = await world.ingest([make_raw(amount=1000, description="Inbetalning ett"), make_raw(amount=2000, description="Inbetalning två")])
  assert result["imported"] == 2
  assert result["errors"] == 0
  assert len(world.called("load_invoice_match_pool")) == 2
  assert len(world.called("best_invoice_match")) == 1


async def test_suggests_the_open_rot_rut_payout_request_for_a_matching_skatteverket_income_row(world: IngestWorld) -> None:
  request_id = str(uuid4())
  # The hint column references the begäran: a real row, as the TS's mocked Supabase never checked.
  await world.session.execute(
    text("""
      INSERT INTO rot_rut_payout_requests (id, company_id, user_id, deduction_type, name, status, requested_total, file_name)
      VALUES (CAST(:id AS uuid), :c, :u, 'rot', 'ROT 2026-07', 'submitted', 3000, 'rot.xml')
    """),
    {"id": request_id, "c": world.company, "u": world.user.id},
  )
  world.rot_rut_pool = [
    {"id": request_id, "name": "ROT 2026-07", "deduction_type": "rot", "status": "submitted", "requested_total": 3000, "decided_total": None,
     "settlement_journal_entry_id": None},
  ]  # fmt: skip
  result = await world.ingest([make_raw(amount=3000, description="Skatteverket utbetalning")])
  assert result["imported"] == 1
  assert result["auto_matched_invoices"] == 1
  [row] = await world.inserted(result)
  assert str(row["potential_rot_rut_payout_request_id"]) == request_id
  assert not world.called("evaluate_mapping_rules")


async def test_recognises_a_bundled_rot_rut_payout_sum_of_several_begaran_without_persisting_a_hint(world: IngestWorld) -> None:
  def request(name: str, requested_total: int) -> dict:
    return {"id": str(uuid4()), "name": name, "deduction_type": "rot", "status": "submitted", "requested_total": requested_total,
            "decided_total": None, "settlement_journal_entry_id": None}  # fmt: skip

  world.rot_rut_pool = [request("ROT 2026-07", 3000), request("ROT 2026-08", 2250)]
  result = await world.ingest([make_raw(amount=5250, description="Skatteverket utbetalning")])
  assert result["imported"] == 1
  assert result["auto_matched_invoices"] == 1
  [row] = await world.inserted(result)
  assert row["potential_rot_rut_payout_request_id"] is None
  assert not world.called("evaluate_mapping_rules")


async def test_demotes_a_high_confidence_supplier_invoice_match_to_potential_supplier_invoice_id(world: IngestWorld) -> None:
  si = await insert_supplier_invoice(
    world.session, world.company, world.user.id, total=29890, invoice_date=date(2026, 6, 5), due_date=date(2026, 7, 5), payment_reference=None,
    supplier_name="Nordljus Advokatbyrå AB",
  )  # fmt: skip
  raw = make_raw(date="2026-06-08", amount=-29890, description="Nordljus Advo BG 0000001234567 Bg-bet. via internet")
  result = await world.ingest([raw])
  assert result["imported"] == 1
  assert result["auto_matched_invoices"] == 1
  [row] = await world.inserted(result)
  assert row["potential_supplier_invoice_id"] == si
  # The hard link is reserved for completed matches (payment voucher booked).
  assert row["supplier_invoice_id"] is None


async def test_does_not_attempt_invoice_matching_for_expenses(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(amount=-350)])
  assert result["imported"] == 1
  assert result["auto_matched_invoices"] == 0
  assert not world.called("get_best_invoice_match")
  assert not world.called("load_invoice_match_pool")
  assert not world.called("best_invoice_match")


# ── 6-7. Auto-categorization ──


async def test_auto_categorizes_when_mapping_confidence_is_at_least_0_8(world: IngestWorld) -> None:
  world.mapping = make_mapping_result(confidence=0.85, requires_review=False)
  world.journal_entry = {"id": str(await posted_entry(world.session, world.company, world.user, [("5410", 500, 0), ("1930", 0, 500)]))}
  result = await world.ingest([make_raw(amount=-500, mcc_code=5411, merchant_name="ICA")])
  assert result["auto_categorized"] == 1
  [(company_id, user_id, tx, mapping, _options)] = world.called("create_transaction_journal_entry")
  assert company_id == world.company
  assert user_id == world.user.id
  assert tx["id"] == result["transaction_ids"][0]
  assert mapping["confidence"] == 0.85
  # Booked on arrival by a confident mapping rule: nobody chose it.
  [row] = await world.inserted(result)
  assert str(row["journal_entry_id"]) == world.journal_entry["id"]
  assert row["link_basis"] == "system_derived"
  assert row["link_evidence"] == {"score": 0.85}


async def test_hands_the_posting_the_link_basis_the_row_is_stamped_with(world: IngestWorld) -> None:
  """The business event half of 'auto-categorizes when mapping confidence >= 0.8' (the posting port pilot)."""
  world.mapping = make_mapping_result(confidence=0.85, requires_review=False)
  world.journal_entry = {"id": str(uuid4())}
  await world.ingest([make_raw(amount=-500, mcc_code=5411, merchant_name="ICA")])
  [(*_, options)] = world.called("create_transaction_journal_entry")
  assert options["options"]["businessEvent"]["linkBasis"]["link_basis"] == "system_derived"


async def test_skips_auto_categorization_when_confidence_is_below_0_8(world: IngestWorld) -> None:
  world.mapping = make_mapping_result(confidence=0.6)
  result = await world.ingest([make_raw(amount=-200)])
  assert result["auto_categorized"] == 0
  assert not world.called("create_transaction_journal_entry")


async def test_skips_auto_categorization_when_requires_review_is_true_even_if_confidence_is_high(world: IngestWorld) -> None:
  world.mapping = make_mapping_result(confidence=0.95, requires_review=True)
  result = await world.ingest([make_raw(amount=-800)])
  assert result["auto_categorized"] == 0
  assert not world.called("create_transaction_journal_entry")


# ── 8-9. Totals ──


async def test_returns_correct_ingest_result_totals(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(external_id="ext-a", amount=-100), make_raw(external_id="ext-b", amount=-200)])
  assert result["imported"] == 2
  assert result["duplicates"] == 0
  assert result["errors"] == 0
  assert result["auto_categorized"] == 0
  assert result["auto_matched_invoices"] == 0
  assert [r["external_id"] for r in await world.inserted(result)] == ["ext-a", "ext-b"]


async def test_handles_a_mixed_batch_of_new_transactions_duplicates_and_errors(world: IngestWorld) -> None:
  await world.stored(external_id="ext-dup", tx_date="2023-01-01", amount=-1, original_description="Annat", import_source="test")
  world.invoice_match = {"invoice": await _open_invoice(world), "confidence": 0.95, "matchReason": "Exact amount match"}
  world.mapping = make_mapping_result(confidence=0.85)
  world.journal_entry = {"id": str(uuid4())}
  rows = [make_raw(external_id="ext-new", amount=3000), make_raw(external_id="ext-dup", amount=-150), make_raw(external_id="ext-err", amount=-75)]
  async with refuse_insert(world.session, "Insert failed", when="NEW.external_id = 'ext-err'"):
    result = await world.ingest(rows)
  assert result["imported"] == 1
  assert result["duplicates"] == 1
  assert result["errors"] == 1
  assert result["auto_matched_invoices"] == 1
  assert result["auto_categorized"] == 0  # skipped: the invoice match continues
  assert [r["external_id"] for r in await world.inserted(result)] == ["ext-new"]


async def test_returns_zero_totals_for_an_empty_input_array(world: IngestWorld) -> None:
  assert await world.ingest([]) == {
    "imported": 0,
    "duplicates": 0,
    "duplicates_by_reason": {"external_id_match": 0, "content_match_booked": 0, "content_match_unbooked": 0},
    "skipped": [],
    "reconciled": 0,
    "auto_categorized": 0,
    "auto_matched_invoices": 0,
    "errors": 0,
    "transaction_ids": [],
    "enriched_updated": 0,
  }


async def test_continues_processing_when_invoice_matching_throws(world: IngestWorld) -> None:
  world.invoice_match = RuntimeError("Network error")
  world.invoice_pools = [RuntimeError("Network error")]
  result = await world.ingest([make_raw(amount=1000)])
  assert result["imported"] == 1
  assert result["auto_matched_invoices"] == 0
  assert result["errors"] == 0


async def test_continues_processing_when_auto_categorization_throws(world: IngestWorld) -> None:
  world.mapping = RuntimeError("Mapping error")
  result = await world.ingest([make_raw(amount=-400)])
  assert result["imported"] == 1
  assert result["auto_categorized"] == 0
  assert result["errors"] == 0


async def test_never_auto_reconciles_imported_transactions_to_existing_gl_lines(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(amount=-500, external_id="ext-recon")])
  assert result["imported"] == 1
  assert result["reconciled"] == 0
  [row] = await world.inserted(result)
  assert row["journal_entry_id"] is None


# ── rawInsertOnly ──


async def test_skips_reconciliation_matching_and_categorization_when_raw_insert_only_is_set(world: IngestWorld) -> None:
  result = await world.ingest([make_raw(amount=5000, description="Payment received")], {"rawInsertOnly": True})
  assert result["imported"] == 1
  assert result["reconciled"] == 0
  assert result["auto_categorized"] == 0
  assert result["auto_matched_invoices"] == 0
  assert not world.called("get_best_invoice_match")
  assert not world.called("load_invoice_match_pool")
  assert not world.called("best_invoice_match")
  assert not world.called("evaluate_mapping_rules")
  assert not world.called("load_open_rot_rut_payout_requests")


async def test_still_deduplicates_when_raw_insert_only_is_set(world: IngestWorld) -> None:
  await world.stored(external_id="ext-dup-raw", tx_date="2023-01-01", amount=-1, original_description="Annat", import_source="test")
  result = await world.ingest([make_raw(external_id="ext-dup-raw")], {"rawInsertOnly": True})
  assert result["duplicates"] == 1
  assert result["imported"] == 0


# ── The checked bank insert boundary ──


@pytest.mark.parametrize("rejected", [False, True], ids=["inserted", "route-changed"])
async def test_persists_bank_context_rows_through_the_checked_rpc_and_propagates_its_outcome(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch, rejected: bool
) -> None:
  route = await world.bank_route("1930")
  plain = spy_plain_insert(monkeypatch)
  raw = make_raw(bank_connection_id=route["connectionId"], import_source="enable_banking")
  options = {"rawInsertOnly": True, "settlementAccount": "1930", "bankRoute": {**route, "token": "stale"} if rejected else route}
  result = await world.ingest([raw], options)
  assert plain == []
  assert result["imported"] == (0 if rejected else 1)
  assert result["errors"] == (1 if rejected else 0)
  if rejected:
    assert result["first_error"]["code"] == "PT409"
    assert result["first_error"]["message"] == "BANK_INGEST_ROUTE_CHANGED"
  else:
    [row] = await world.inserted(result)
    assert str(row["cash_account_id"]) == route["cashAccountId"]
    assert row["import_source"] == "enable_banking"


# crm#1767: a wallet with no fixed currency (PayPal, stored as SEK) sends rows in each currency it holds. The SEK rows land;
# the others are set aside and counted instead of the whole batch being refused.
def _bank_batch(route: dict[str, Any], *currencies: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
  rows = [
    make_raw(bank_connection_id=route["connectionId"], import_source="enable_banking", external_id=f"eb_{i}_{c}", currency=c) for i, c in enumerate(currencies)
  ]
  return rows, {"rawInsertOnly": True, "settlementAccount": "1930", "bankRoute": route}


async def test_sets_aside_bank_rows_in_another_currency_than_the_route_and_imports_the_rest(world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  plain = spy_plain_insert(monkeypatch)
  result = await world.ingest(*_bank_batch(await world.bank_route("1930"), "USD", "SEK", "eur", "USD"))
  assert plain == []
  assert (result["imported"], result["duplicates"], result["errors"]) == (1, 0, 0)
  [row] = await world.inserted(result)
  assert (row["external_id"], row["currency"]) == ("eb_1_SEK", "SEK")
  assert result["other_currency"] == {"USD": 2, "EUR": 1}


async def test_imports_nothing_and_fails_nothing_when_every_bank_row_is_in_another_currency(world: IngestWorld) -> None:
  result = await world.ingest(*_bank_batch(await world.bank_route("1930"), "USD"))
  assert (result["imported"], result["duplicates"], result["errors"], result["transaction_ids"]) == (0, 0, 0, [])
  assert result["other_currency"] == {"USD": 1}


async def test_omits_other_currency_when_every_bank_row_matches_the_route(world: IngestWorld) -> None:
  result = await world.ingest(*_bank_batch(await world.bank_route("1930"), "sek"))
  assert result["imported"] == 1
  assert "other_currency" not in result


@pytest.mark.parametrize(("connection", "settlement"), [("other-connection", "1930"), (None, "1931")], ids=["another connection", "another ledger account"])
async def test_still_refuses_a_bank_batch_for_before_anything_is_read(world: IngestWorld, connection: str | None, settlement: str) -> None:
  rows, options = _bank_batch(await world.bank_route("1930"), "SEK")
  rows[0]["bank_connection_id"] = connection or rows[0]["bank_connection_id"]
  async with statements(world.session) as seen:
    with pytest.raises(RuntimeError, match="Bank ingest context does not match the fetched batch"):
      await world.ingest(rows, {**options, "settlementAccount": settlement})
  assert seen == []


# Root-cause guard: every RawTransaction field reaches the transactions row under its column name (the TS followed it to the
# insert payload, and a pg test from there into insert_bank_transaction). See fixtures/full_raw_transaction.py.
@pytest.mark.parametrize("via_bank_route", [True, False], ids=["the checked bank RPC", "a plain insert"])
async def test_puts_every_raw_transaction_field_in_the_inserted_row(world: IngestWorld, via_bank_route: bool) -> None:
  options: dict[str, Any] = {"rawInsertOnly": True}
  if via_bank_route:
    route = await world.bank_route("1930")
    connection = route["connectionId"]
    options |= {"settlementAccount": "1930", "bankRoute": route}
  else:
    connection = await world.connection()
  document = await insert_document(world.session, world.company, world.user.id)
  raw = dict(full_raw_transaction(bank_connection_id=connection, raw_document_id=str(document)))
  result = await world.ingest([raw], options)
  assert "first_error" not in result
  [row] = await world.inserted(result)
  description, _split = raw.pop("description"), raw.pop("parts")
  stored = {k: str(v) if isinstance(v, UUID | date) else v for k, v in row.items()}
  assert {k: stored[k] for k in raw} == raw
  assert row["original_description"] == description
  assert row["enriched_at"] is not None


async def test_refuses_a_bank_row_whose_raw_document_is_another_companys(world: IngestWorld) -> None:
  """No TS case here: insert_bank_transaction's own check, in Python now (bank-ingest-route.pg.test.ts has the rest)."""
  rows, options = _bank_batch(await world.bank_route("1930"), "SEK")
  document = await insert_document(world.session, await insert_company(world.session, world.user.id, name="Annat AB"), world.user.id)
  result = await world.ingest([{**rows[0], "raw_document_id": str(document)}], options)
  assert result["imported"] == 0
  assert result["first_error"]["message"] == "BANK_INGEST_TRANSACTION_INVALID"


async def test_labels_a_bank_row_with_its_connections_aggregator_whatever_the_row_says(world: IngestWorld) -> None:
  """No TS case here: insert_bank_transaction's import_source, in Python now."""
  rows, options = _bank_batch(await world.bank_route("1930", aggregator="open_payments"), "SEK")
  [row] = await world.inserted(await world.ingest(rows, options))
  assert row["import_source"] == "open_payments"


@pytest.mark.parametrize("via_bank_route", [True, False], ids=["the checked bank RPC", "a plain insert"])
async def test_counts_an_external_id_another_writer_stored_mid_batch_as_a_duplicate(world: IngestWorld, via_bank_route: bool) -> None:
  options: dict = {"rawInsertOnly": True}
  raw = make_raw(import_source="enable_banking")
  if via_bank_route:
    route = await world.bank_route("1930")
    raw["bank_connection_id"] = route["connectionId"]
    options = {"rawInsertOnly": True, "settlementAccount": "1930", "bankRoute": route}
  else:
    raw["bank_connection_id"] = await world.connection()
  message = 'duplicate key value violates unique constraint "idx_transactions_company_external_id"'
  async with refuse_insert(world.session, message, errcode="23505"):
    result = await world.ingest([raw], options)
  assert result["imported"] == 0
  assert result["duplicates"] == 1
  assert result["errors"] == 0
  assert result["transaction_ids"] == []
  assert "first_error" not in result
  # Named per row like every other skip; the stored row's id is not known here (the index refused, nothing was read).
  assert result["skipped"] == [
    {"external_id": raw["external_id"], "reason": "external_id_match", "matched_external_id": raw["external_id"], "matched_transaction_id": None}
  ]
  assert result["duplicates_by_reason"] == {"external_id_match": 1, "content_match_booked": 0, "content_match_unbooked": 0}


async def test_still_counts_a_unique_violation_on_any_other_constraint_as_an_error(world: IngestWorld) -> None:
  message = 'duplicate key value violates unique constraint "transactions_pkey"'
  async with refuse_insert(world.session, message, errcode="23505"):
    result = await world.ingest([make_raw()], {"rawInsertOnly": True})
  assert result["imported"] == 0
  assert result["duplicates"] == 0
  assert result["errors"] == 1
  assert result["first_error"]["code"] == "23505"
  assert result["first_error"]["message"] == message


async def test_refuses_a_bank_batch_when_the_cash_account_read_fails_instead_of_inserting_null_bindings(
  world: IngestWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
  route = await world.bank_route("1930")
  plain = spy_plain_insert(monkeypatch)
  rpc_calls: list = []
  from api.open_banking import ingest_route

  real_rpc = ingest_route.insert_bank_transaction_rpc

  async def rpc(*args, **kwargs):
    rpc_calls.append(args)
    return await real_rpc(*args, **kwargs)

  monkeypatch.setattr(ingest_route, "insert_bank_transaction_rpc", rpc)
  raw = make_raw(bank_connection_id=route["connectionId"])
  async with failing_statement(world.session, "FROM cash_accounts WHERE company_id", "lookup unavailable"):
    with pytest.raises(RuntimeError, match="lookup unavailable"):
      await world.ingest([raw], {"rawInsertOnly": True, "settlementAccount": "1930", "bankRoute": route})
  assert plain == []
  assert rpc_calls == []


# ── FX rates (issue #442): each non-SEK row is priced at the rate of its OWN date ──


async def test_fetches_an_exchange_rate_per_unique_currency_date_pair(world: IngestWorld) -> None:
  world.rate = {"currency": "USD", "rate": Decimal("9.2"), "date": "2026-05-07"}
  rows = [
    make_raw(amount=-100, currency="USD", date="2026-05-07", external_id="usd-a"),
    make_raw(amount=-50, currency="USD", date="2026-05-08", external_id="usd-b"),
    make_raw(amount=-200, currency="EUR", date="2026-05-07", external_id="eur-a"),
    make_raw(amount=-300, currency="USD", date="2026-05-07", external_id="usd-c"),
  ]
  await world.ingest(rows)
  pairs = [(currency, day) for currency, day in world.called("fetch_exchange_rate")]
  assert len(pairs) == 3
  assert ("USD", "2026-05-07") in pairs
  assert ("USD", "2026-05-08") in pairs
  assert ("EUR", "2026-05-07") in pairs


async def test_does_not_fetch_a_rate_for_sek_transactions(world: IngestWorld) -> None:
  await world.ingest([make_raw(amount=-100, currency="SEK", date="2026-05-07")])
  assert not world.called("fetch_exchange_rate")


async def test_continues_normally_when_booked_transaction_map_query_fails(world: IngestWorld) -> None:
  async with failing_statement(world.session, "journal_entry_id IS NOT NULL AND date >=", "Query failed"):
    result = await world.ingest([make_raw(amount=-200)])
  assert result["imported"] == 1
  assert result["duplicates"] == 0


@pytest.mark.parametrize(
  ("amount", "rate", "amount_sek"),
  [(33.33, "11.5", "383.30"), (30, "10.9455", "328.37"), (-1.5, "11.23", "-16.85"), (-250.5, "11.05", "-2768.03")],
)
async def test_rounds_a_half_ore_conversion_away_from_zero(world: IngestWorld, amount: float, rate: str, amount_sek: str) -> None:
  world.rate = {"currency": "EUR", "rate": Decimal(rate), "date": "2026-05-07"}
  result = await world.ingest([make_raw(amount=amount, currency="EUR", date="2026-05-07")])
  [row] = await world.inserted(result)
  assert row["amount_sek"] == Decimal(amount_sek)


async def test_prices_a_foreign_row_at_its_date_rate(world: IngestWorld) -> None:
  # The insert half of the FX case: amount_sek = sekOfForeign(amount, rate), and the rate's value and date.
  world.rate = {"currency": "USD", "rate": Decimal("10.4567"), "date": "2026-05-06"}
  result = await world.ingest([make_raw(amount=-123.45, currency="USD", date="2026-05-07")])
  [row] = await world.inserted(result)
  assert row["amount_sek"] == Decimal("-1290.88")
  assert row["exchange_rate"] == Decimal("10.4567")
  assert row["exchange_rate_date"] == date(2026, 5, 6)
  count = (await world.session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c"), {"c": world.company})).scalar_one()
  assert count == 1
