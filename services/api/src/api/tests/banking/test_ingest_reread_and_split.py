"""Port of src/lib/transactions/__tests__/ingest.test.ts, part 3 (the bank payment order's debit, the update on an Open
Payments re-read, the Bankgirot split): ingest_transactions (api.transactions.ingest) against the migrated database (see
ingest_world.py; parts 1 and 2 are test_ingest_lib.py and test_ingest_pipeline.py).

The matchers and the split come with the rest of ingest.ts, so the cases about them are strict ingest_head. The TS mocked the
settle, the invoice scorer and the split's booking and ran the order matcher, the part suggestions and the part store for
real; so do these. `updates['transactions']` and `inserts[...]` are what the rows hold afterwards. What the hints point at
are real invoices, for the foreign keys.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.conftest import refuse
from api.tests.banking.ingest_world import Bag, IngestLog, IngestWorld, failing_statement, ingest_head, install, make_raw, seam, statements
from api.tests.banking.match_fakes import insert_customer, insert_invoice, insert_supplier, insert_supplier_invoice
from api.tests.banking.test_ingest_characterisation import payment_order
from api.transactions import ingest
from api.transactions.ingest import enrichment_patch
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ORDER_E2E = "ACC00000000000000000000000000000001"
NOW = "2026-10-13T05:00:00.000Z"
STORED_ID = "eb_SE1_2026-10-12_125000_0"

matchers = ingest_head("the suggestion passes are the ingest matchers")
split = ingest_head("the Bankgirot split is stored and suggested")
part_suggestions = pytest.mark.needs_stub("api.invoices.bank_open_invoices.BANK_OPEN_INVOICES")


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> IngestWorld:
  w = IngestWorld(session, company, user)
  install(w, monkeypatch)
  return w


async def match_log(world: IngestWorld) -> list[dict[str, Any]]:
  rows = await world.session.execute(text("SELECT * FROM payment_match_log WHERE company_id = :c OR user_id = :u"), {"c": world.company, "u": world.user.id})
  return [dict(r) for r in rows.mappings()]


# ── The debit of a bank payment order ──


async def executed_order(world: IngestWorld) -> dict[str, Any]:
  """arcimOrder: an executed order for a real supplier invoice, paid from the company's one bank account."""
  invoice = await insert_supplier_invoice(world.session, world.company, world.user.id, status="approved", total=10, supplier_name="Exempel Systems AB")
  return payment_order(
    str(uuid4()),
    company_id=str(world.company),
    user_id=str(world.user.id),
    supplier_invoice_id=str(invoice),
    status="executed",
    provider="open_payments",
    provider_payment_id="pay-arcim-1",
    provider_status="ACSC",
    amount=10,
    requested_execution_date="2026-10-13",
    cash_account_id=await world.cash("1930", is_primary=True),
    end_to_end_id=ORDER_E2E,
    payee_bankgiro="55778815",
    payee_name="Exempel Systems AB",
    reference_type="message",
    reference="001",
    executed_at="2026-10-13T00:45:00Z",
  )


def swedbank_debit(**overrides: Any) -> dict[str, Any]:
  return make_raw(
    date="2026-10-13", amount=-10, description="EXEMPEL SYSTEMS BG 0000055778815", reference="Bg-bet. via internet", import_source="open_payments", **overrides
  )


SETTLED = {"ok": True, "journalEntryId": str(uuid4()), "orderLinked": True, "linkedBy": "trigger"}


def assert_settled(world: IngestWorld, order: dict[str, Any], tx_id: str, confidence: float, basis: str) -> None:
  [(call,)] = world.called("settle_order_with_debit")
  assert call["order"]["id"] == order["id"]
  assert call["transaction"]["id"] == tx_id
  assert float(call["confidence"]) == confidence
  assert call["basis"] == basis


@pytest.mark.asyncio
class TestPaymentOrderDebit:
  @matchers
  async def test_books_the_invoice_of_the_bank_payment_whose_end_to_end_id_the_debit_carries_case_insensitively_before_any_heuristic(
    self, world: IngestWorld
  ) -> None:
    order = {**await executed_order(world), "status": "accepted", "provider_payment_id": "pay-1", "amount": 1000, "end_to_end_id": "ACC0F3A"}
    world.payment_orders, world.settle = [order], SETTLED
    result = await world.ingest([make_raw(amount=-1000, end_to_end_id="acc0f3a", import_source="open_payments")])
    assert world.called("load_open_payment_orders") == [(world.company,)]
    assert_settled(world, order, result["transaction_ids"][0], 0.99, "end_to_end_id")
    assert result["auto_matched_invoices"] == 1
    # Booked, not suggested: no hint, no heuristic, no auto-categorisation.
    [row] = await world.inserted(result)
    assert row["potential_supplier_invoice_id"] is None
    assert not world.called("evaluate_mapping_rules")
    assert not world.called("create_transaction_journal_entry")

  @matchers
  async def test_books_the_swedbank_debit_of_an_executed_order_which_carries_no_end_to_end_id_by_amount_account_date_and_the_zero_padded_bankgiro(
    self, world: IngestWorld
  ) -> None:
    order = await executed_order(world)
    world.payment_orders, world.settle = [order], SETTLED
    result = await world.ingest([swedbank_debit(value_date="2026-10-13")])
    assert_settled(world, order, result["transaction_ids"][0], 0.98, "payee")
    assert result["auto_matched_invoices"] == 1
    [row] = await world.inserted(result)
    assert row["potential_supplier_invoice_id"] is None
    assert not world.called("evaluate_mapping_rules")

  @matchers
  async def test_keeps_the_suggestion_when_the_orders_debit_cannot_be_booked_a_locked_period_as_before(self, world: IngestWorld) -> None:
    order = await executed_order(world)
    world.payment_orders = [order]
    world.settle = {"ok": False, "reason": "booking_failed", "code": "TARGET_PERIOD_LOCKED"}
    result = await world.ingest([swedbank_debit()])
    [row] = await world.inserted(result)
    assert str(row["potential_supplier_invoice_id"]) == order["supplier_invoice_id"]
    [logged] = await match_log(world)
    assert (logged["action"], str(logged["supplier_invoice_id"]), logged["match_method"]) == ("auto_suggested", order["supplier_invoice_id"], "payment_order")
    assert float(logged["match_confidence"]) == 0.98
    assert logged["new_state"] == {
      "payment_order_id": order["id"],
      "matched_by": "payee",
      "auto_settle_refused": "booking_failed",
      "code": "TARGET_PERIOD_LOCKED",
    }
    assert result["auto_matched_invoices"] == 1
    # A suggestion only: nothing is booked.
    assert not world.called("evaluate_mapping_rules")
    assert not world.called("create_transaction_journal_entry")

  @matchers
  async def test_reads_the_open_orders_once_per_batch_never_for_a_raw_insert_and_runs_the_heuristics_for_a_debit_no_order_explains(
    self, world: IngestWorld
  ) -> None:
    world.payment_orders = [await executed_order(world)]
    await world.ingest([make_raw(amount=-50), make_raw(amount=-60)])
    assert len(world.called("load_open_payment_orders")) == 1
    assert not world.called("settle_order_with_debit")
    assert len(world.called("evaluate_mapping_rules")) == 2
    await world.ingest([make_raw(amount=-50)], {"rawInsertOnly": True})
    assert len(world.called("load_open_payment_orders")) == 1


# ── Open Payments re-read: a stored row comes back richer and is UPDATED instead of only skipped ──


ENRICHED: dict[str, Any] = {
  "reference": "1001000000017",
  "merchant_name": "Kund AB",
  "counterparty_account": "5050-1055",
  "counterparty_org_number": "5560160680",
  "balance_after": Decimal("20500.5"),
  "is_enriched": True,
}


def stored_income(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "tx-stored",
    "external_id": STORED_ID,
    "date": "2026-10-12",
    "amount": Decimal(1250),
    "currency": "SEK",
    "description": "Bg-inbetalning",
    "original_description": "Bg-inbetalning",
    "import_source": "open_payments",
    "is_enriched": False,
    **overrides,
  }


def reread_income(**overrides: Any) -> dict[str, Any]:
  return make_raw(
    **{
      "external_id": STORED_ID,
      "date": "2026-10-12",
      "amount": 1250,
      "description": "Bg-inbetalning",
      "import_source": "open_payments",
      **ENRICHED,
      **overrides,
    }
  )


class TestEnrichmentPatch:
  def test_takes_the_reference_when_it_differs_the_counterparty_and_end_to_end_id_only_where_the_row_has_none_and_never_the_identity_or_booking_fields(
    self,
  ) -> None:
    stored = stored_income(counterparty_account="kept-account", journal_entry_id="je-1", title_edited_at="2026-10-12T10:00:00Z")
    raw = reread_income(amount=999, date="2026-10-11", description="Other", end_to_end_id="E2E-1", mcc_code=5411)
    # Exactly these: never amount, date, description, title_edited_at, a booking anchor, is_ignored or category.
    assert enrichment_patch(stored, raw, NOW) == (
      {
        "reference": "1001000000017",
        "merchant_name": "Kund AB",
        "counterparty_org_number": "5560160680",
        "end_to_end_id": "E2E-1",
        "mcc_code": 5411,
        "balance_after": Decimal("20500.5"),
        "is_enriched": True,
        "enriched_at": NOW,
      },
      True,
    )

  def test_is_null_when_the_re_read_brings_nothing_richer_and_a_flag_or_balance_alone_changes_no_matching_key(self) -> None:
    stored = stored_income(**ENRICHED, enriched_at="2026-10-12T04:00:00Z") | {"is_enriched": True}
    assert enrichment_patch(stored, reread_income(), NOW) == (None, False)
    # The same reference with a blank incoming one, or the same amounts as numeric strings: nothing to say.
    assert enrichment_patch({**stored, "balance_after": "20500.50"}, reread_income(reference="  "), NOW)[0] is None
    keys = {k: ENRICHED[k] for k in ("reference", "merchant_name", "counterparty_account", "counterparty_org_number")}
    assert enrichment_patch(stored_income(**keys), reread_income(), NOW) == (
      {"balance_after": Decimal("20500.5"), "is_enriched": True, "enriched_at": NOW},
      False,
    )
    # An enriched row never becomes unenriched again.
    assert enrichment_patch(stored, reread_income(is_enriched=False), NOW)[0] is None

  def test_takes_the_payee_the_enriched_re_read_names_over_the_payment_type_the_first_read_put_there_and_the_iban_it_adds_ph_196(self) -> None:
    # The bank's first read of a foreign payment names only the payment type, in every text field; its daily enrichment
    # adds the payee.
    kind = "UTLANDSBETALNING"
    stored = stored_income(
      amount=Decimal(-5000), description=kind, original_description=kind, merchant_name=kind, reference=kind, is_enriched=None, journal_entry_id="je-1"
    )
    reread = make_raw(
      external_id=STORED_ID, date="2026-10-12", amount=-5000, description=kind, import_source="open_payments", merchant_name="Payee AS", reference=kind,
      counterparty_iban="NO9386011117947",
    )  # fmt: skip
    # The bank text and the booking stay as they were.
    assert enrichment_patch(stored, reread, NOW) == ({"merchant_name": "Payee AS", "counterparty_iban": "NO9386011117947"}, True)

  def test_keeps_a_name_another_feed_stored_an_open_payments_re_read_never_replaces_an_enable_banking_payee_with_its_own_word(self) -> None:
    stored = stored_income(**{**ENRICHED, "import_source": "enable_banking", "merchant_name": "Payee AS"})
    assert enrichment_patch(stored, reread_income(merchant_name="UTLANDSBETALNING"), NOW)[0] is None
    # Where that feed stored no name, the re-read fills it.
    assert enrichment_patch({**stored, "merchant_name": None}, reread_income(), NOW)[0] == {"merchant_name": "Kund AB"}

  @pytest.mark.parametrize("name", [None, "  ", " Kund AB "])
  def test_leaves_the_stored_name_when_the_re_read_sends_none_or_the_same_one(self, name: str | None) -> None:
    assert enrichment_patch(stored_income(**ENRICHED), reread_income(merchant_name=name), NOW)[0] is None

  def test_stores_a_foreign_purchases_instructed_amount_and_currency_and_the_banks_rate_only_on_a_sek_account(self) -> None:
    def raw(**overrides: Any) -> dict[str, Any]:
      return make_raw(currency="SEK", amount=-125.5, import_source="open_payments", **overrides)

    sek = {"currency": "SEK", "amount": Decimal("-125.5"), "exchange_rate": None, "import_source": "open_payments"}
    assert enrichment_patch(sek, raw(instructed_amount=-11.9, instructed_currency="eur", exchange_rate=11.26), NOW) == (
      {"instructed_amount": -11.9, "instructed_currency": "EUR", "exchange_rate": 11.26},
      False,
    )
    # The row in the account currency: no instructed amount, whatever the bank attached.
    assert enrichment_patch(sek, raw(instructed_amount=-125.5, instructed_currency="SEK", exchange_rate=1), NOW)[0] is None
    # A foreign-currency account keeps the Riksbanken SEK rate in exchange_rate.
    eur = {"currency": "EUR", "amount": Decimal(-40), "exchange_rate": Decimal("11.3"), "amount_sek": Decimal(-452), "import_source": "open_payments"}
    purchase = make_raw(currency="EUR", amount=-40, import_source="open_payments", instructed_amount=-44.1, instructed_currency="USD", exchange_rate=0.907)
    assert enrichment_patch(eur, purchase, NOW) == ({"instructed_amount": -44.1, "instructed_currency": "USD"}, False)


async def store(world: IngestWorld, **overrides: Any) -> UUID:
  row = stored_income(**overrides)
  del row["id"]
  return await world.stored(tx_date=row.pop("date"), **row)


def enriched_columns(row: dict[str, Any]) -> dict[str, Any]:
  return {k: row[k] for k in ENRICHED}


@pytest.mark.asyncio
class TestUpdateOnReread:
  @matchers
  async def test_updates_a_stored_unbooked_row_with_the_new_reference_and_payer_counts_it_and_runs_the_customer_invoice_pass_on_it(
    self, world: IngestWorld
  ) -> None:
    stored = await store(world)
    invoice = await insert_invoice(world.session, world.company, world.user.id, invoice_number="1001")
    world.invoice_match = {"invoice": Bag(id=str(invoice)), "confidence": 0.99, "matchReason": "OCR-referens matchar fakturanummer 1001"}
    result = await world.ingest([reread_income()])
    assert (result["imported"], result["duplicates"], result["errors"]) == (0, 1, 0)
    assert (result["enriched_updated"], result["auto_matched_invoices"]) == (1, 1)
    assert result["skipped"] == [
      {"external_id": STORED_ID, "reason": "external_id_match", "matched_external_id": STORED_ID, "matched_transaction_id": str(stored)}
    ]
    row = await world.row(stored)
    assert enriched_columns(row) == ENRICHED
    assert row["enriched_at"] is not None
    assert row["potential_invoice_id"] == invoice
    # The pass scored the stored row as it now reads: with the reference.
    [(tx, _pool, _min)] = world.called("best_invoice_match")
    assert (tx["id"], tx["reference"], tx["amount"]) == (str(stored), "1001000000017", 1250)
    [logged] = await match_log(world)
    assert (logged["action"], logged["invoice_id"], float(logged["match_confidence"])) == ("auto_suggested", invoice, 0.99)
    assert not world.called("evaluate_mapping_rules")

  async def test_still_imports_the_batch_when_the_stored_rows_of_the_re_read_cannot_be_read_leaves_those_rows_as_stored_and_logs_it(
    self, world: IngestWorld, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    log = IngestLog([])
    monkeypatch.setattr(ingest, "log", log)
    stored = await store(world)
    fresh = make_raw(date="2026-10-12", amount=-300, description="Kortköp", import_source="open_payments")
    async with failing_statement(world.session, "SELECT * FROM transactions WHERE company_id", "Request-URI Too Large"):
      result = await world.ingest([reread_income(), fresh])
    assert (result["imported"], result["duplicates"], result["errors"], result["enriched_updated"]) == (1, 1, 0, 0)
    [inserted] = await world.inserted(result)
    assert inserted["external_id"] == fresh["external_id"]
    assert (await world.row(stored))["reference"] is None
    [line] = [line for line in log.lines if line["level"] == "warn"]
    assert line["msg"] == "stored rows of the re-read unreadable: the re-read rows stay as stored"
    assert line["storedIds"] == 1

  @matchers
  async def test_keeps_the_hint_a_row_already_carries_unless_the_re_read_brings_a_reference_match(self, world: IngestWorld) -> None:
    old = await insert_invoice(world.session, world.company, world.user.id, invoice_number="1000")
    other = await insert_invoice(world.session, world.company, world.user.id, invoice_number="1002")
    stored = await store(world, potential_invoice_id=old)
    world.invoice_match = {"invoice": Bag(id=str(other)), "confidence": 0.8, "matchReason": "Exakt belopp"}
    result = await world.ingest([reread_income()])
    assert len(world.called("best_invoice_match")) == 1
    assert (result["enriched_updated"], result["auto_matched_invoices"]) == (1, 0)
    assert (await world.row(stored))["potential_invoice_id"] == old

  async def test_gives_a_booked_row_only_the_enrichable_fields_never_its_amount_text_or_journal_link_and_no_suggestion_pass(self, world: IngestWorld) -> None:
    stored = await store(world, ledger="1930", description="Min titel")
    before = await world.row(stored)
    result = await world.ingest([reread_income()])
    assert (result["duplicates"], result["enriched_updated"], result["auto_matched_invoices"]) == (1, 1, 0)
    row = await world.row(stored)
    assert enriched_columns(row) == ENRICHED
    changed = {k for k in row if row[k] != before[k]}
    assert changed - {"updated_at"} == {*ENRICHED, "enriched_at"}
    assert not world.called("load_invoice_match_pool")
    assert not world.called("best_invoice_match")

  @matchers
  async def test_books_the_debit_of_an_executed_payment_order_once_the_re_read_brings_the_end_to_end_id(self, world: IngestWorld) -> None:
    order = await executed_order(world)
    world.payment_orders, world.settle = [order], SETTLED
    external_id = "eb_SE1_2026-10-13_-1000_0"
    text_ = "EXEMPEL SYSTEMS BG 0000055778815"
    stored = await store(
      world, external_id=external_id, date="2026-10-13", amount=Decimal(-10), description=text_, original_description=text_,
      cash_account_id=UUID(order["cash_account_id"]),
    )  # fmt: skip
    raw = make_raw(
      external_id=external_id, date="2026-10-13", amount=-10, description=text_, import_source="open_payments", end_to_end_id=ORDER_E2E, is_enriched=True
    )
    result = await world.ingest([raw])
    row = await world.row(stored)
    assert (row["end_to_end_id"], row["is_enriched"]) == (ORDER_E2E, True)
    assert_settled(world, order, str(stored), 0.99, "end_to_end_id")
    assert (result["imported"], result["duplicates"], result["enriched_updated"], result["auto_matched_invoices"]) == (0, 1, 1, 1)

  async def test_leaves_an_enable_banking_duplicate_exactly_as_before_no_read_of_the_stored_row_no_update(self, world: IngestWorld) -> None:
    stored = await store(world)
    async with statements(world.session) as seen:
      result = await world.ingest([reread_income(import_source="enable_banking")])
    assert (result["imported"], result["duplicates"], result["enriched_updated"]) == (0, 1, 0)
    assert not any("SELECT * FROM transactions" in s or "UPDATE transactions" in s for s in seen)
    assert (await world.row(stored))["reference"] is None

  async def test_writes_nothing_when_the_re_read_brings_nothing_richer_and_a_viewers_raw_import_updates_without_the_passes(self, world: IngestWorld) -> None:
    await store(world, **ENRICHED)
    async with statements(world.session) as seen:
      unchanged = await world.ingest([reread_income()])
    assert (unchanged["duplicates"], unchanged["enriched_updated"]) == (1, 0)
    assert not any("UPDATE transactions" in s for s in seen)

    plain = await store(world, external_id="eb_SE1_2026-10-12_125000_1")
    raw = await world.ingest([reread_income(external_id="eb_SE1_2026-10-12_125000_1")], {"rawInsertOnly": True})
    assert (raw["duplicates"], raw["enriched_updated"]) == (1, 1)
    assert enriched_columns(await world.row(plain)) == ENRICHED
    assert not world.called("best_invoice_match")

  async def test_never_fails_the_batch_on_an_update_that_is_refused_the_row_stays_as_it_was_the_next_row_is_unaffected(self, world: IngestWorld) -> None:
    stored = await store(world)
    fresh = make_raw(import_source="open_payments", amount=-80, external_id="eb_SE1_2026-10-12_-8000_0", date="2026-10-12")
    async with refuse(world.session, "transactions", "UPDATE", "row locked"):
      result = await world.ingest([reread_income(), fresh])
    assert (result["imported"], result["duplicates"], result["errors"], result["enriched_updated"]) == (1, 1, 0, 0)
    assert [r["external_id"] for r in await world.inserted(result)] == [fresh["external_id"]]
    assert (await world.row(stored))["reference"] is None
    assert not world.called("best_invoice_match")


# ── The Bankgirot split (bank_transaction_parts): one part per payer of a deposit or payee of a payout ──


def part(amount: Any, **overrides: Any) -> dict[str, Any]:
  return {
    "amount": Decimal(amount),
    "currency": "SEK",
    "counterparty_name": "Kund AB",
    "counterparty_org_number": "5560160680",
    "counterparty_account": "5050-1055",
    "reference": None,
    "invoice_numbers": [],
    "message": None,
    "provider_part_id": None,
    **overrides,
  }


def two_parts() -> list[dict[str, Any]]:
  return [part(500, reference="10017", provider_part_id="P1"), part(1000, invoice_numbers=["1002"], provider_part_id="P2")]


def split_deposit(**overrides: Any) -> dict[str, Any]:
  return make_raw(
    **{"import_source": "open_payments", "amount": 1500, "date": "2026-10-12", "description": "Bg-inbetalning", "parts": two_parts(), **overrides}
  )


MARKED = ("bankgiro_split", 0.95, None, None)


def marker(row: dict[str, Any]) -> tuple[Any, ...]:
  confidence = row["potential_match_confidence"]
  return row["potential_match_method"], confidence and float(confidence), row["potential_invoice_id"], row["potential_supplier_invoice_id"]


class Split:
  """The two open invoices a Kund AB deposit pays. OCR references: the number's digits plus a Luhn check digit."""

  def __init__(self, world: IngestWorld) -> None:
    self.world = world
    self.ids: dict[str, UUID] = {}

  async def seed(self) -> None:
    w = self.world
    customer = await insert_customer(w.session, w.company, w.user.id, name="Kund AB")
    await w.session.execute(text("UPDATE customers SET customer_type = 'swedish_business', org_number = '5560160680' WHERE id = :id"), {"id": customer})
    for number, total in (("1001", 500), ("1002", 1000)):
      self.ids[number] = await insert_invoice(w.session, w.company, w.user.id, invoice_number=number, total=total, customer_id=customer)

  async def pool(self, *numbers: str) -> Bag:
    rows = await self.world.session.execute(
      text("SELECT i.*, to_jsonb(c) AS customer FROM invoices i JOIN customers c ON c.id = i.customer_id WHERE i.id = ANY(:ids) ORDER BY i.invoice_number"),
      {"ids": [self.ids[n] for n in numbers]},
    )
    return Bag(invoices=[Bag(ingest._row(r)) for r in rows.mappings()])

  async def parts(self, tx_id: Any) -> list[dict[str, Any]]:
    rows = await self.world.session.execute(
      text("SELECT * FROM bank_transaction_parts WHERE transaction_id = CAST(:t AS uuid) ORDER BY seq"), {"t": str(tx_id)}
    )
    return [dict(r) for r in rows.mappings()]

  async def suggestions(self, tx_id: Any) -> list[tuple[Any, ...]]:
    return [(p["seq"], p["amount"], p["suggested_invoice_id"], p["suggested_supplier_invoice_id"], p["suggestion_reason"]) for p in await self.parts(tx_id)]


@pytest_asyncio.fixture
async def deposit(world: IngestWorld) -> Split:
  s = Split(world)
  await s.seed()
  world.invoice_pools = [await s.pool("1001", "1002")]
  return s


@pytest.mark.asyncio
class TestBankgirotSplit:
  @part_suggestions
  @split
  async def test_stores_the_parts_of_a_deposit_on_insert_with_the_invoice_behind_each_marks_the_complete_split_and_skips_the_single_invoice_pass(
    self, world: IngestWorld, deposit: Split
  ) -> None:
    result = await world.ingest([split_deposit()])
    assert (result["imported"], result["errors"], result["auto_matched_invoices"]) == (1, 0, 1)
    [row] = await world.inserted(result)
    assert await deposit.suggestions(row["id"]) == [
      (1, 500, deposit.ids["1001"], None, "ocr_exact"),
      (2, 1000, deposit.ids["1002"], None, "invoice_number"),
    ]
    first, second = await deposit.parts(row["id"])
    assert (first["reference"], first["invoice_numbers"], first["provider_part_id"]) == ("10017", [], "P1")
    assert (second["reference"], second["invoice_numbers"], second["provider_part_id"]) == (None, ["1002"], "P2")
    for stored in (first, second):
      assert (stored["company_id"], stored["currency"], stored["counterparty_name"]) == (world.company, "SEK", "Kund AB")
      assert stored["counterparty_org_number"] == "5560160680"
    assert marker(row) == MARKED
    [logged] = await match_log(world)
    assert (logged["action"], logged["match_method"], float(logged["match_confidence"])) == ("auto_suggested", "bankgiro_split", 0.95)
    assert logged["new_state"] == {
      "allocations": [
        {"seq": 1, "amount": 500, "invoice_id": str(deposit.ids["1001"])},
        {"seq": 2, "amount": 1000, "invoice_id": str(deposit.ids["1002"])},
      ]
    }
    # The row is explained by its parts: no single-invoice hint, no auto-categorisation.
    assert not world.called("best_invoice_match")
    assert not world.called("evaluate_mapping_rules")

  @pytest.mark.needs_stub("api.invoices.customer_payment_auto_book.DEPOSIT_SPLIT_BOOKING")
  @split
  async def test_books_a_complete_split_whose_every_part_names_its_invoice_by_ocr_where_the_company_switched_auto_booking_on_crm_2226(
    self, world: IngestWorld, deposit: Split, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.common.composition.deposit_split_booking import DEPOSIT_SPLIT_BOOKING
    from api.transactions.deposit_split_booking import DepositSplitBooking

    async def is_on(*_args: Any) -> bool:
      return True

    async def book(_ctx: Any, transaction_id: Any, allocations: Any) -> Bag:
      world.record("book_split", str(transaction_id), [(str(a["invoice_id"]), a["amount"]) for a in allocations])
      return Bag(ok=True, journalEntryId=str(uuid4()))

    fake = DepositSplitBooking(is_on=is_on, allocations=DEPOSIT_SPLIT_BOOKING.allocations, book=book)
    seam(monkeypatch, "api.common.composition.deposit_split_booking", "DEPOSIT_SPLIT_BOOKING", fake)
    by_ocr = [part(500, reference="10017", provider_part_id="P1"), part(1000, reference="10025", provider_part_id="P2")]
    result = await world.ingest([split_deposit(parts=by_ocr)])
    assert (result["imported"], result["errors"], result["auto_matched_invoices"], result["auto_booked_payments"]) == (1, 0, 1, 1)
    allocations = [(str(deposit.ids["1001"]), 500), (str(deposit.ids["1002"]), 1000)]
    assert world.called("book_split") == [(result["transaction_ids"][0], allocations)]
    assert not world.called("best_invoice_match")

    # A part named in a message, not by OCR: the split stays a suggestion. (Another day: not the same row again.)
    suggested = await world.ingest([split_deposit(date="2026-10-14")])
    assert (suggested["imported"], suggested["auto_matched_invoices"]) == (1, 1)
    assert "auto_booked_payments" not in suggested
    assert len(world.called("book_split")) == 1

  @part_suggestions
  @split
  async def test_stores_a_single_part_without_a_split_marker_and_keeps_the_single_invoice_path(self, world: IngestWorld, deposit: Split) -> None:
    world.invoice_pools = [await deposit.pool("1001")]
    world.invoice_match = {"invoice": Bag(id=str(deposit.ids["1001"])), "confidence": 0.99, "matchReason": "OCR-referens matchar fakturanummer 1001"}
    result = await world.ingest([split_deposit(amount=500, parts=[part(500, reference="10017")])])
    assert (result["imported"], result["auto_matched_invoices"]) == (1, 1)
    [row] = await world.inserted(result)
    assert await deposit.suggestions(row["id"]) == [(1, 500, deposit.ids["1001"], None, "ocr_exact")]
    assert marker(row) == (None, None, deposit.ids["1001"], None)
    assert len(world.called("best_invoice_match")) == 1

  @part_suggestions
  @split
  async def test_stores_the_parts_of_a_payout_against_the_supplier_pool(self, world: IngestWorld, deposit: Split) -> None:
    """The second half of 'stores a single part without a split marker ... and the parts of a payout against the supplier
    pool': the parts resolve against the batch's open supplier invoices."""
    s, c, u = world.session, world.company, world.user.id
    supplier = await insert_supplier(s, c, u, name="Tele2 Sverige AB")
    await s.execute(text("UPDATE suppliers SET bankgiro = '5020-3103' WHERE id = :id"), {"id": supplier})
    by_ocr = await insert_supplier_invoice(s, c, u, supplier_id=supplier, total=1200, payment_reference="4711000000009")
    by_number = await insert_supplier_invoice(s, c, u, supplier_id=supplier, total=300, supplier_invoice_number="INV-9")
    tele2 = {"counterparty_name": "TELE2", "counterparty_account": "5020-3103"}
    parts = [part(-1200, reference="4711000000009", **tele2), part(-300, invoice_numbers=["INV-9"], **tele2)]
    result = await world.ingest([split_deposit(amount=-1500, parts=parts)])
    assert (result["imported"], result["auto_matched_invoices"]) == (1, 1)
    [row] = await world.inserted(result)
    assert await deposit.suggestions(row["id"]) == [(1, -1200, None, by_ocr, "ocr_exact"), (2, -300, None, by_number, "invoice_number")]
    assert [p["counterparty_name"] for p in await deposit.parts(row["id"])] == ["TELE2", "TELE2"]
    assert marker(row) == MARKED
    assert not world.called("load_invoice_match_pool")

  @part_suggestions
  @split
  async def test_replaces_the_parts_on_an_open_payments_re_read_and_clears_the_single_hint_the_split_contradicts(
    self, world: IngestWorld, deposit: Split
  ) -> None:
    # Already enriched: the re-read changes nothing on the row itself, only the split.
    raw = split_deposit()
    stored = await store(world, **ENRICHED, external_id=raw["external_id"], amount=Decimal(1500), potential_invoice_id=deposit.ids["1001"])
    result = await world.ingest([raw])
    assert (result["imported"], result["duplicates"], result["errors"]) == (0, 1, 0)
    assert (result["enriched_updated"], result["auto_matched_invoices"]) == (0, 1)
    assert len(await deposit.parts(stored)) == 2
    assert marker(await world.row(stored)) == MARKED
    assert not world.called("best_invoice_match")
    # Replaced, never appended.
    await world.ingest([raw])
    assert len(await deposit.parts(stored)) == 2

  async def test_never_reads_a_split_for_an_enable_banking_row(self, world: IngestWorld, deposit: Split) -> None:
    """The second half of 'replaces the parts on an Open Payments re-read ...'."""
    result = await world.ingest([split_deposit(import_source="enable_banking")])
    assert (result["imported"], result["auto_matched_invoices"]) == (1, 0)
    [row] = await world.inserted(result)
    assert await deposit.parts(row["id"]) == []
    assert marker(row) == (None, None, None, None)

  @split
  async def test_stores_a_booked_rows_parts_unsuggested_and_without_a_marker(self, world: IngestWorld, deposit: Split) -> None:
    raw = split_deposit()
    booked = await store(world, **ENRICHED, external_id=raw["external_id"], amount=Decimal(1500), ledger="1930")
    result = await world.ingest([raw])
    assert (result["duplicates"], result["enriched_updated"], result["auto_matched_invoices"]) == (1, 0, 0)
    assert await deposit.suggestions(booked) == [(1, 500, None, None, None), (2, 1000, None, None, None)]
    assert marker(await world.row(booked)) == (None, None, None, None)
    assert not world.called("load_invoice_match_pool")

  @part_suggestions
  @split
  async def test_drops_a_stale_marker_when_the_split_no_longer_explains_the_row(self, world: IngestWorld, deposit: Split) -> None:
    """The second half of 'stores a booked row's parts unsuggested ...': invoice 1002 got paid another way, so the second
    part finds nothing, the row's marker goes and the parts stay."""
    raw = split_deposit()
    marked = {"potential_match_method": "bankgiro_split", "potential_match_confidence": Decimal("0.95")}
    stored = await store(world, **ENRICHED, **marked, external_id=raw["external_id"], amount=Decimal(1500))
    world.invoice_pools = [await deposit.pool("1001")]
    result = await world.ingest([raw])
    assert (result["duplicates"], result["auto_matched_invoices"]) == (1, 0)
    assert [s[2] for s in await deposit.suggestions(stored)] == [deposit.ids["1001"], None]
    assert marker(await world.row(stored)) == (None, None, None, None)
    assert not world.called("best_invoice_match")

  @part_suggestions
  @split
  async def test_never_fails_the_batch_on_a_refused_parts_write_the_row_is_imported_and_gets_the_single_invoice_pass(
    self, world: IngestWorld, deposit: Split
  ) -> None:
    async with refuse(world.session, "bank_transaction_parts", "INSERT", "permission denied"):
      result = await world.ingest([split_deposit()])
    assert (result["imported"], result["errors"], result["auto_matched_invoices"]) == (1, 0, 0)
    assert await deposit.parts(result["transaction_ids"][0]) == []
    assert len(world.called("best_invoice_match")) == 1
