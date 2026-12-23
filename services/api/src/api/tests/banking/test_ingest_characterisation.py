"""Port of src/lib/transactions/__tests__/ingest-characterisation.test.ts (9): ingest_transactions' suggestion passes, as a
registry of matchers (api.common.composition.ingest_matchers), and the package gate in front of them.

Each batch's recording is compared with the TS's snapshot (ingest_characterisation_world has the harness). Branches the
fixture reaches (see "reaches every branch" below): an OCR hit, an end-to-end debit, a Swedbank amount debit, a refused
settle that leaves a hint, a refused settle whose hint is refused (the heuristics run), strong, weak and ambiguous supplier
matches, a strong match the pool no longer holds, ROT/RUT 1:1 and set, a ROT/RUT hint that fails, claims between rows and
between the split and the passes, a mapping rule that books and one that wants review, a complete and an incomplete split
and one that throws, re-reads (a stronger hint, a hint that stands, an order debit, a weak hint that stands, a booked row, a
split, nothing new), a raw insert, an invoice pool that fails, a scorer that throws and a settle that throws.
"""

from collections.abc import Collection
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.banking.ingest_characterisation_world import (
  ARCIM_INVOICE,
  ARCIM_ORDER,
  CASH_ACCOUNT,
  COMPANY,
  INGEST_TS,
  USER,
  CharacterisationWorld,
  Recording,
  Setup,
  comparable,
  expected_recording,
)
from api.tests.banking.ingest_world import failing_statement
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, behind_pin("files", INGEST_TS, "the suggestion passes, re-read enrichment, the split and the package gate")]

OPTIONS = {"settlementAccount": "1930"}
RAW_OPTIONS = {**OPTIONS, "rawInsertOnly": True}


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> CharacterisationWorld:
  monkeypatch.delenv("FORTKNOX_INGEST_PACKAGE_GATING", raising=False)
  return CharacterisationWorld(session, company, user, monkeypatch)


# ── fixtures ──


def raw(external_id: str, **overrides: Any) -> dict[str, Any]:
  return {
    "external_id": external_id,
    "date": "2026-10-12",
    "description": "Bankrad",
    "amount": -1,
    "currency": "SEK",
    "mcc_code": None,
    "merchant_name": None,
    "reference": None,
    "import_source": "open_payments",
    **overrides,
  }


def stored(external_id: str, tx_date: str, amount: float, description: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": f"st:{external_id}",
    "external_id": external_id,
    "date": date.fromisoformat(tx_date),
    "amount": amount,
    "description": description,
    "original_description": description,
    "currency": "SEK",
    "import_source": "open_payments",
    "is_enriched": False,
    **overrides,
  }


def part(amount: float, seq: int) -> dict[str, Any]:
  return {
    "amount": amount,
    "currency": "SEK",
    "counterparty_name": f"Betalare {seq}",
    "counterparty_org_number": None,
    "counterparty_account": None,
    "reference": None,
    "invoice_numbers": [],
    "message": None,
    "provider_part_id": f"P{seq}",
  }


def supplier_invoice(invoice_id: str, total: float, supplier: str = "Leverantör AB", **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id,
    "supplier": supplier,
    "status": "approved",
    "currency": "SEK",
    "invoice_date": date(2024, 6, 1),
    "due_date": date(2024, 7, 1),
    "total": total,
    "remaining_amount": total,
    **overrides,
  }


def rot_rut_request(request_id: str, total: float) -> dict[str, Any]:
  return {
    "id": request_id,
    "name": f"Begäran {request_id}",
    "deduction_type": "rot",
    "status": "submitted",
    "requested_total": total,
    "decided_total": None,
    "settlement_journal_entry_id": None,
  }


def payment_order(order_id: str, **overrides: Any) -> dict[str, Any]:
  """order() of lib/payments/orders/__tests__/fixtures.ts."""
  return {
    "id": order_id,
    "company_id": COMPANY,
    "user_id": USER,
    "purpose": "supplier_invoice",
    "supplier_invoice_id": f"inv-{order_id}",
    "salary_run_id": None,
    "employee_id": None,
    "batch_id": None,
    "status": "approved",
    "amount": 737.5,
    "currency": "SEK",
    "requested_execution_date": "2031-10-21",
    "cash_account_id": "acct-1",
    "payee_type": "bankgiro",
    "payee_bankgiro": "50501055",
    "payee_plusgiro": None,
    "payee_clearing": None,
    "payee_account": None,
    "payee_iban": None,
    "payee_bic": None,
    "payee_name": "Derome Bygg AB",
    "reference_type": "ocr",
    "reference": "4400112233",
    "end_to_end_id": f"ACC{order_id:0<32}",
    "provider": None,
    "provider_payment_id": None,
    "provider_status": None,
    "executed_at": None,
    "matched_transaction_id": None,
    "supplier_invoice_payment_id": None,
    "matched_at": None,
    **overrides,
  }


def arcim_order() -> dict[str, Any]:
  return payment_order(
    ARCIM_ORDER,
    supplier_invoice_id=ARCIM_INVOICE,
    status="executed",
    provider="open_payments",
    provider_payment_id="pay-arcim-1",
    provider_status="ACSC",
    amount=10,
    requested_execution_date="2026-10-13",
    cash_account_id=CASH_ACCOUNT,
    end_to_end_id="ACC00000000000000000000000000000001",
    payee_bankgiro="55778815",
    payee_name="Exempel Systems AB",
    reference_type="message",
    reference="001",
    executed_at="2026-10-13T00:45:00Z",
  )


def executed_order(order_id: str, amount: float, supplier_invoice_id: str, payee_name: str) -> dict[str, Any]:
  """An order the platform sent, settleable, matched by amount, account and date."""
  return payment_order(
    order_id,
    status="executed",
    provider_payment_id=f"pay-{order_id}",
    amount=amount,
    requested_execution_date="2026-10-14",
    cash_account_id=CASH_ACCOUNT,
    payee_bankgiro="99887766",
    payee_name=payee_name,
    supplier_invoice_id=supplier_invoice_id,
  )


REREAD_E2E = "ACCREREAD0000000000000000000000000"


def suggestions(kind: str, *ids: str | None) -> list[dict[str, str | None]]:
  empty: dict[str, str | None] = {"suggested_invoice_id": None, "suggested_supplier_invoice_id": None}
  return [{**empty, kind: i} for i in ids]


def open_payments_setup() -> Setup:
  invoices = (
    ("inv-split-a", 1000, "OCR-SPLIT-A"),
    ("inv-split-b", 2000, None),
    ("inv-ocr", 1250, "OCR-1001"),
    ("inv-700", 700, None),
    ("inv-reread", 2000.5, "OCR-2002"),
    ("inv-650b", 650, None),
  )
  october = {"invoice_date": date(2026, 10, 1), "due_date": date(2026, 10, 31)}
  return Setup(
    invoices=[{"id": i, "total": total, "ocr": ocr} for i, total, ocr in invoices],
    payment_orders=[
      payment_order("po-e2e", status="accepted", provider_payment_id="pay-e2e", amount=1000, end_to_end_id="ACC0F3A", supplier_invoice_id="si-e2e"),
      arcim_order(),
      executed_order("po-refused", 250, "si-refused", "Byggvaror Norr AB"),
      executed_order("po-refused-2", 420, "si-po2", "Lagerhuset AB"),
      payment_order("po-reread", status="accepted", provider_payment_id="pay-reread", amount=737.5, end_to_end_id=REREAD_E2E, supplier_invoice_id="si-reread"),
    ],
    settle={
      "po-e2e": {"ok": True},
      ARCIM_ORDER: {"ok": True},
      "po-refused": {"ok": False, "reason": "booking_failed", "code": "TARGET_PERIOD_LOCKED"},
      "po-refused-2": {"ok": False, "reason": "amount_mismatch"},
      "po-reread": {"ok": True},
    },
    rot_rut=[rot_rut_request("rr-1", 5000), rot_rut_request("rr-2", 1500), rot_rut_request("rr-3", 2500), rot_rut_request("rr-4", 800)],
    split={
      "op-split-complete": {"complete": True, "suggestions": suggestions("suggested_invoice_id", "inv-split-a", "inv-split-b")},
      "op-split-incomplete": {"complete": False, "suggestions": suggestions("suggested_invoice_id", "inv-split-b", None)},
      "op-split-supplier": {"complete": True, "suggestions": suggestions("suggested_supplier_invoice_id", "si-split", "si-split-b")},
      "op-split-throws": "throw",
      "op-reread-split": {"complete": True, "suggestions": suggestions("suggested_invoice_id", "inv-reread-split", "inv-reread-split-b")},
    },
    mapping={
      "SPOTIFY": {"confidence": 0.9},
      "KONTORSGIGANTEN 420": {"confidence": 0.9},
      "ELEKTRO GROSSISTEN": {"confidence": 0.9},
      "OKAND": {"confidence": 0.95, "requires_review": True},
    },
    supplier_invoices=[
      supplier_invoice("si-e2e", 1000, "Elektro Grossisten AB", payment_reference="5550001"),
      supplier_invoice(ARCIM_INVOICE, 10, "Exempel Systems AB"),
      supplier_invoice("si-refused", 250, "Byggvaror Norr AB", payment_reference="5550250"),
      supplier_invoice("si-po2", 420, "Lagerhuset AB"),
      supplier_invoice("si-kontor", 418, "Kontorsgiganten AB"),
      supplier_invoice("si-ocr", 1200, "Revisorerna AB", payment_reference="7777001"),
      supplier_invoice("si-weak", 333, "Pappersgrossen AB"),
      supplier_invoice("si-amb-1", 640, "Stadbolaget AB", **october),
      supplier_invoice("si-amb-2", 640, "Stadbolaget AB", **october),
      supplier_invoice("si-split", 900, "Delad Leverans AB", payment_reference="9990900"),
      supplier_invoice("si-reread", 737.5, "Omlast AB"),
    ],
    transactions=[
      stored("op-reread-ocr", "2026-10-05", 2000.5, "Bg-inbetalning", potential_invoice_id="inv-old"),
      stored("op-reread-stands", "2026-10-05", 650, "Bg-inbetalning", potential_invoice_id="inv-650a"),
      stored("op-reread-e2e", "2026-10-06", -737.5, "Omlast"),
      stored("op-reread-supplier", "2026-10-06", -335, "PAPPERSGROSSEN", potential_supplier_invoice_id="si-weak"),
      stored("op-reread-booked", "2026-10-07", -55, "Bokad rad", journal_entry_id="je-old"),
      stored("op-reread-split", "2026-10-07", 1800, "Bg-inbetalning", is_enriched=True),
      stored("op-reread-same", "2026-10-08", -12, "Samma"),
    ],
    rows=[
      # Income
      raw("op-split-complete", date="2026-10-10", amount=3000, description="Bg-inbetalning", parts=[part(1000, 1), part(2000, 2)]),
      raw("op-ocr", date="2026-10-10", amount=1250, description="Inbetalning", reference="OCR-1001"),
      raw("op-ocr-again", date="2026-10-10", amount=1250, description="Inbetalning igen", reference="OCR-1001"),
      raw("op-claimed-by-split", date="2026-10-10", amount=1000, description="Delbetalning", reference="OCR-SPLIT-A"),
      raw("op-split-incomplete", date="2026-10-11", amount=700, description="Bg-inbetalning", parts=[part(400, 1), part(300, 2)]),
      raw("op-rotrut-single", date="2026-10-11", amount=5000, description="SKATTEVERKET"),
      raw("op-rotrut-set", date="2026-10-11", amount=4000, description="SKATTEVERKET"),
      raw("op-rotrut-hint-fails", date="2026-10-11", amount=800, description="Skatteverket utbetalning"),
      raw("op-scorer-throws", date="2026-10-11", amount=321, description="KASTA"),
      raw("op-split-throws", date="2026-10-11", amount=60, description="Bg-inbetalning", parts=[part(30, 1), part(30, 2)]),
      raw("op-zero", date="2026-10-11", amount=0, description="Nollrad"),
      # Expense
      raw("op-e2e", date="2026-10-12", amount=-1000, description="Betalning", end_to_end_id="acc0f3a"),
      raw(
        "op-swedbank",
        date="2026-10-13",
        value_date="2026-10-13",
        amount=-10,
        description="EXEMPEL SYSTEMS BG 0000055778815",
        reference="Bg-bet. via internet",
      ),
      raw("op-refused", date="2026-10-14", amount=-250, description="BETALNING 250"),
      raw("op-refused-hint-fails", date="2026-10-14", amount=-420, description="KONTORSGIGANTEN 420"),
      raw("op-supplier-strong", date="2026-10-14", amount=-1200, description="Revision", reference="7777001"),
      raw("op-supplier-strong-again", date="2026-10-14", amount=-1200, description="Revision igen", reference="7777001"),
      raw("op-supplier-weak", date="2026-10-10", amount=-335, description="PAPPERSGROSSEN"),
      raw("op-supplier-ambiguous", date="2026-10-10", amount=-640, description="Stadning oktober"),
      raw("op-split-supplier", date="2026-10-12", amount=-900, description="Bg-betalning", parts=[part(-600, 1), part(-300, 2)]),
      raw("op-claimed-supplier", date="2026-10-12", amount=-900, description="Delad igen", reference="9990900"),
      raw("op-after-settle", date="2026-10-12", amount=-1000, description="ELEKTRO GROSSISTEN", reference="5550001"),
      raw("op-mapping", date="2026-10-12", amount=-99, description="SPOTIFY"),
      raw("op-mapping-review", date="2026-10-12", amount=-45, description="OKAND"),
      # Re-reads of stored rows (Layer 1)
      raw("op-reread-ocr", date="2026-10-05", amount=2000.5, description="Bg-inbetalning", reference="OCR-2002", is_enriched=True),
      raw("op-reread-stands", date="2026-10-05", amount=650, description="Bg-inbetalning", merchant_name="Kund Sex AB"),
      raw("op-reread-e2e", date="2026-10-06", amount=-737.5, description="Omlast", end_to_end_id=REREAD_E2E),
      raw("op-reread-supplier", date="2026-10-06", amount=-335, description="PAPPERSGROSSEN", counterparty_org_number="5566778899"),
      raw("op-reread-booked", date="2026-10-07", amount=-55, description="Bokad rad", reference="NY-REF"),
      raw("op-reread-split", date="2026-10-07", amount=1800, description="Bg-inbetalning", parts=[part(800, 1), part(1000, 2)]),
      raw("op-reread-same", date="2026-10-08", amount=-12, description="Samma"),
    ],
  )


def raw_insert_setup() -> Setup:
  base = open_payments_setup()
  by_id = {r["external_id"]: r for r in base.rows}
  return replace(base, rows=[by_id[i] for i in ("op-split-complete", "op-swedbank", "op-ocr", "op-reread-ocr")])


def failures_setup() -> Setup:
  """An invoice pool that fails on every income row, a settle that throws."""
  return replace(
    open_payments_setup(),
    invoice_pool_fails=True,
    payment_orders=[executed_order("po-throws", 77, "si-throws", "Kastare AB")],
    settle={"po-throws": "throw"},
    rot_rut=[],
    split={},
    transactions=[],
    supplier_invoices=[supplier_invoice("si-throws", 77, "Kastare AB", payment_reference="7070707")],
    rows=[
      raw("fail-income-1", date="2026-10-14", amount=500, description="KUND BETALAR"),
      raw("fail-income-2", date="2026-10-14", amount=600, description="KUND BETALAR IGEN"),
      raw("fail-settle", date="2026-10-14", amount=-77, description="KASTARE", reference="7070707"),
      raw("fail-mapping", date="2026-10-14", amount=-99, description="SPOTIFY"),
    ],
  )


class TestSuggestionPasses:
  async def test_an_open_payments_batch_new_rows_through_every_pass_and_re_reads(self, world: CharacterisationWorld) -> None:
    snapshot = "an Open Payments batch: new rows through every pass, and re-reads"
    assert comparable(await world.record(open_payments_setup(), OPTIONS), snapshot) == expected_recording(snapshot)

  async def test_a_raw_insert_rows_and_splits_stored_re_read_enrichment_written_no_pass_and_no_loader(self, world: CharacterisationWorld) -> None:
    snapshot = "a raw insert: rows and splits stored, re-read enrichment written, no pass and no loader"
    recorded = await world.record(raw_insert_setup(), RAW_OPTIONS)
    assert recorded.loads == {}
    assert comparable(recorded, snapshot) == expected_recording(snapshot)

  async def test_failures_an_invoice_pool_that_fails_on_every_income_row_a_settle_that_throws_the_heuristics_after_it(
    self, world: CharacterisationWorld
  ) -> None:
    snapshot = "failures: an invoice pool that fails on every income row, a settle that throws, the heuristics after it"
    assert comparable(await world.record(failures_setup(), OPTIONS), snapshot) == expected_recording(snapshot)

  async def test_reaches_every_branch_the_parity_proof_relies_on(self, world: CharacterisationWorld) -> None:
    recorded = await world.record(open_payments_setup(), OPTIONS)

    def updated(column: str, value: str) -> int:
      return sum(1 for w in recorded.updates(column) if w["payload"][column] == value)

    # Customer invoice: an OCR hit, a claimed invoice never offered twice, a stronger re-read hint.
    counts = {i: updated("potential_invoice_id", i) for i in ("inv-ocr", "inv-split-a", "inv-700", "inv-reread", "inv-650b")}
    assert counts == {"inv-ocr": 1, "inv-split-a": 0, "inv-700": 1, "inv-reread": 1, "inv-650b": 0}
    # Payment orders: end-to-end, the Swedbank payee debit, a refused settle that leaves a hint.
    assert {"end_to_end_id", "payee", "amount_account_date"} <= {c["basis"] for c in recorded.calls("settleOrderWithDebit")}
    assert updated("potential_supplier_invoice_id", "si-refused")
    # A refused hint falls through to the heuristics: weak, then the mapping rule books.
    assert updated("potential_supplier_invoice_id", "si-kontor")
    # Supplier heuristics: strong (once: the pool drains), weak, ambiguous.
    counts = {i: updated("potential_supplier_invoice_id", i) for i in ("si-ocr", "si-weak", "si-amb-1", "si-split", "si-e2e")}
    assert counts == {"si-ocr": 1, "si-weak": 1, "si-amb-1": 1, "si-split": 0, "si-e2e": 0}
    # ROT/RUT: 1:1, the set, the hint that fails.
    assert updated("potential_rot_rut_payout_request_id", "rr-1")
    logged = [w["payload"]["new_state"] for w in recorded.trace if w.get("table") == "payment_match_log"]
    assert {"rot_rut_payout_request_ids": ["rr-3", "rr-2"]} in logged
    assert updated("potential_rot_rut_payout_request_id", "rr-4")
    # The mapping rule: books three rows, one wants review.
    booked = [c["tx"] for c in recorded.calls("createTransactionJournalEntry")]
    assert booked == ["tx:op-refused-hint-fails", "tx:op-after-settle", "tx:op-mapping"]
    # The split: complete, incomplete, throws, on a re-read.
    assert [c["tx"] for c in recorded.calls("applyTransactionSplit")] == [
      "tx:op-split-complete",
      "tx:op-split-incomplete",
      "tx:op-split-throws",
      "tx:op-split-supplier",
      "st:op-reread-split",
    ]
    assert (recorded.result["enriched_updated"], recorded.result["duplicates"], recorded.result["errors"]) == (5, 7, 0)


# ── the package gate (FORTKNOX_INGEST_PACKAGE_GATING) ──

SWITCH_TABLE = "company_capability_config"
# Kundfakturor's obligation probes (companies.modules.obligations), read only once it is switched off.
CUSTOMER_INVOICE_PROBES = frozenset({"invoices", "recurring_invoice_schedules", "collection_cases", "rot_rut_payout_requests"})


def assert_runs_as_with_the_flag_off(flag_on: Recording, flag_off: Recording, probes: Collection[str] = ()) -> None:
  assert (flag_on.result, flag_on.trace, flag_on.loads, flag_on.logs) == (flag_off.result, flag_off.trace, flag_off.loads, flag_off.logs)
  assert_gate_reads(flag_on, flag_off, probes)


def assert_gate_reads(flag_on: Recording, flag_off: Recording, probes: Collection[str] = ()) -> None:
  """The gate's own reads: the switch, once per batch, then any probes."""
  assert flag_on.reads.count(SWITCH_TABLE) == 1
  assert set(flag_on.reads) >= {SWITCH_TABLE, *probes}
  if not probes:
    assert not CUSTOMER_INVOICE_PROBES & set(flag_on.reads)
  assert not {SWITCH_TABLE, *CUSTOMER_INVOICE_PROBES} & set(flag_off.reads)


def pass_line(recorded: Recording) -> tuple[list[str], Any]:
  """Which passes the batch's log line counted, and the packages it skipped."""
  line = next((entry for entry in recorded.logs if entry["msg"] == "ingest suggestion passes"), {})
  return sorted(line.get("passes", {})), line.get("packagesOff")


class TestPackageGate:
  @pytest.fixture
  def gate(self, monkeypatch: pytest.MonkeyPatch) -> Any:
    return lambda: monkeypatch.setenv("FORTKNOX_INGEST_PACKAGE_GATING", "true")

  @pytest.mark.parametrize(
    ("setup", "options"),
    [(open_payments_setup, OPTIONS), (raw_insert_setup, RAW_OPTIONS), (failures_setup, OPTIONS)],
    ids=["open_payments", "raw_insert", "failures"],
  )
  async def test_flag_on_every_package_on_each_batch_runs_exactly_as_with_the_flag_off_plus_the_one_switch_read(
    self, world: CharacterisationWorld, gate: Any, setup: Any, options: dict[str, Any]
  ) -> None:
    flag_off = await world.record(setup(), options)
    gate()
    assert_runs_as_with_the_flag_off(await world.record(setup(), options), flag_off)

  async def test_kundfakturor_off_with_nothing_open_no_customer_pass_and_no_customer_pool_the_supplier_side_runs_as_before(
    self, world: CharacterisationWorld, gate: Any
  ) -> None:
    setup = replace(open_payments_setup(), switched_off=("customer-invoices",))
    flag_off = await world.record(setup, OPTIONS)
    gate()
    flag_on = await world.record(setup, OPTIONS)
    # The customer invoice pool and the open begäran are never read, the sweep never scheduled.
    for name in ("loadInvoiceMatchPool", "bestInvoiceMatch", "scheduleCollectionSweep"):
      assert flag_on.calls(name) == []
    assert flag_on.loads == {"loadOpenPaymentOrders": 1}
    assert flag_off.loads == {"loadOpenPaymentOrders": 1, "loadOpenRotRutPayoutRequests": 1}
    # No customer invoice or begäran hint is written.
    assert flag_on.updates("potential_invoice_id") == []
    assert flag_on.updates("potential_rot_rut_payout_request_id") == []
    # The split still runs, against an empty customer pool.
    split = next(c for c in flag_on.calls("applyTransactionSplit") if c["tx"] == "tx:op-split-complete")
    assert split["pools"]["customerInvoices"] == []
    # The gate read Kundfakturor's obligations, found none, and the log names it.
    assert_gate_reads(flag_on, flag_off, CUSTOMER_INVOICE_PROBES)
    passes, packages_off = pass_line(flag_on)
    assert packages_off == ["customer-invoices"]
    assert [p for p in passes if p.startswith("rot-rut") or p == "customer-invoice"] == []
    assert pass_line(flag_off)[1] is None

    # The expense side is untouched: the same order debits, the same supplier hints.
    def supplier_side(recorded: Recording) -> list[dict[str, Any]]:
      return [*recorded.calls("settleOrderWithDebit"), *recorded.updates("potential_supplier_invoice_id")]

    assert supplier_side(flag_on) == supplier_side(flag_off)
    assert supplier_side(flag_on)

  async def test_kundfakturor_off_while_a_begaran_awaits_its_payout_winding_down_every_matcher_runs_as_with_the_flag_off(
    self, world: CharacterisationWorld, gate: Any
  ) -> None:
    setup = replace(open_payments_setup(), switched_off=("customer-invoices",), pending_payout_requests=("rr-pending",))
    flag_off = await world.record(setup, OPTIONS)
    gate()
    assert_runs_as_with_the_flag_off(await world.record(setup, OPTIONS), flag_off, CUSTOMER_INVOICE_PROBES)

  async def test_a_switch_read_that_fails_runs_every_matcher_as_with_the_flag_off(self, session: AsyncSession, world: CharacterisationWorld, gate: Any) -> None:
    setup = replace(open_payments_setup(), switched_off=("customer-invoices",))
    async with failing_statement(session, f"FROM {SWITCH_TABLE}", "switch read failed"):
      flag_off = await world.record(setup, OPTIONS)
      gate()
      assert_runs_as_with_the_flag_off(await world.record(setup, OPTIONS), flag_off)

  async def test_leverantorsfakturor_off_by_the_profile_with_nothing_open_no_order_or_supplier_pass_the_supplier_pool_never_read(
    self, world: CharacterisationWorld, gate: Any
  ) -> None:
    # Enskild firma starts with the package off; nothing is owed or on its way.
    setup = replace(open_payments_setup(), company_profile="sole-trader", supplier_invoices=[])
    gate()
    flag_on = await world.record(setup, OPTIONS)
    assert flag_on.loads == {"loadOpenRotRutPayoutRequests": 1}
    # The pool reads each invoice with its supplier; the obligation probe reads supplier_invoices alone.
    assert "suppliers" not in flag_on.reads
    assert flag_on.calls("settleOrderWithDebit") == []
    split = next(c for c in flag_on.calls("applyTransactionSplit") if c["tx"] == "tx:op-split-supplier")
    assert split["pools"]["supplierInvoices"] == []
    passes, packages_off = pass_line(flag_on)
    assert packages_off == ["supplier-invoices-and-payments"]
    assert [p for p in passes if p in ("payment-order", "supplier-invoice")] == []
    # The income side still matches: the OCR hint and the ROT/RUT payout.
    assert "inv-ocr" in [w["payload"]["potential_invoice_id"] for w in flag_on.updates("potential_invoice_id")]
    assert "rr-1" in [w["payload"]["potential_rot_rut_payout_request_id"] for w in flag_on.updates("potential_rot_rut_payout_request_id")]
