"""Port of src/lib/transactions/__tests__/ingest.test.ts, part 2 (refused inserts, matching suggestions,
auto-categorization, totals, rawInsertOnly, the checked bank-route boundary, exchange rates, a refused map read):
ingest_transactions (api.transactions.ingest) against the migrated database (see ingest_world.py). Part 1 is
test_ingest_lib.py.

The TS ran findSupplierInvoiceMatch, findRotRutPayoutMatch and findRotRutPayoutSetMatch for real; they are invoicing
stubs here, so those three cases wait for invoicing (needs_stub).
"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_world import IngestWorld, failing_statement, install, make_mapping_result, make_raw, refuse_insert
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.transactions import ingest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def world(session: AsyncSession, company, user: User, monkeypatch: pytest.MonkeyPatch) -> IngestWorld:
  w = IngestWorld(session, company, user)
  install(w, monkeypatch)
  return w


def _spy_plain_insert(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
  """The TS's `inserts['transactions']`: every payload the plain insert path wrote."""
  calls: list[dict] = []
  real = ingest._insert_transaction

  async def spy(session: AsyncSession, payload: dict) -> dict:
    calls.append(payload)
    return await real(session, payload)

  monkeypatch.setattr(ingest, "_insert_transaction", spy)
  return calls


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


async def test_auto_matches_invoices_for_income_transactions(world: IngestWorld) -> None:
  world.invoice_match = {"invoice": {"id": str(uuid4())}, "confidence": 0.95, "matchReason": "OCR reference match"}
  result = await world.ingest([make_raw(amount=5000, description="Payment received")])
  assert result["auto_matched_invoices"] == 1
  [(company_id, tx, min_confidence)] = world.called("get_best_invoice_match")
  assert company_id == world.company
  assert tx["id"] == result["transaction_ids"][0]
  assert min_confidence == 0.50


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


@pytest.mark.needs_stub("api.invoices.service.find_supplier_invoice_match")
async def test_demotes_a_high_confidence_supplier_invoice_match_to_potential_supplier_invoice_id(world: IngestWorld) -> None:
  si = await insert_supplier_invoice(
    world.session, world.company, world.user.id, total=29890, invoice_date=date(2026, 6, 5), due_date=date(2026, 7, 5), payment_reference=None,
    supplier_name="RosholmDell Advokatbyrå AB",
  )  # fmt: skip
  raw = make_raw(date="2026-06-08", amount=-29890, description="RosholmDell Advo BG 0000007746514 Bg-bet. via internet")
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


# ── 6-7. Auto-categorization ──


async def test_auto_categorizes_when_mapping_confidence_is_at_least_0_8(world: IngestWorld) -> None:
  world.mapping = make_mapping_result(confidence=0.85, requires_review=False)
  world.journal_entry = {"id": str(uuid4())}
  result = await world.ingest([make_raw(amount=-500, mcc_code=5411, merchant_name="ICA")])
  assert result["auto_categorized"] == 1
  [(company_id, user_id, tx, mapping)] = world.called("create_transaction_journal_entry")
  assert company_id == world.company
  assert user_id == world.user.id
  assert tx["id"] == result["transaction_ids"][0]
  assert mapping["confidence"] == 0.85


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
  world.invoice_match = {"invoice": {"id": str(uuid4())}, "confidence": 0.95, "matchReason": "Exact amount match"}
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
    "reconciled": 0,
    "auto_categorized": 0,
    "auto_matched_invoices": 0,
    "errors": 0,
    "transaction_ids": [],
    "shadow_scope_drift_candidates": 0,
    "shadow_date_drift_candidates": 0,
  }


async def test_continues_processing_when_invoice_matching_throws(world: IngestWorld) -> None:
  world.invoice_match = RuntimeError("Network error")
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
  plain = _spy_plain_insert(monkeypatch)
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
  plain = _spy_plain_insert(monkeypatch)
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


async def test_prices_a_foreign_row_at_its_date_rate_in_doubles(world: IngestWorld) -> None:
  # The insert half of the FX case: amount_sek = Math.round(amount * rate * 100) / 100, and the rate's value and date.
  world.rate = {"currency": "USD", "rate": Decimal("10.4567"), "date": "2026-05-06"}
  result = await world.ingest([make_raw(amount=-123.45, currency="USD", date="2026-05-07")])
  [row] = await world.inserted(result)
  assert row["amount_sek"] == Decimal("-1290.88")
  assert row["exchange_rate"] == Decimal("10.4567")
  assert row["exchange_rate_date"] == date(2026, 5, 6)
  count = (await world.session.execute(text("SELECT count(*) FROM transactions WHERE company_id = :c"), {"c": world.company})).scalar_one()
  assert count == 1
