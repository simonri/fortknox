"""Port of src/lib/bookkeeping/__tests__/supplier-payment-entries.engine-input.test.ts (5 cases).

Posting port, step 2e: what the supplier payment generators hand the engine, recorded call by call and compared with
Accounted's committed fixture (fixtures/supplier_payment_entries.engine-input.json, copied verbatim), taken before the
producers went through the port. create_supplier_invoice_payment_entry (the 2440 clearing under faktureringsmetoden) and
create_supplier_invoice_cash_entry (the kontantmetoden verifikat) are the generators behind every supplier payment door:
both mark-paid routes and, through create_supplier_bank_match_entry, the dashboard and v1 bank matches and the debit of a
signed payment order. Every argument of every create_journal_entry call is recorded (record_engine_call), trailing absent
ones dropped, with the seeded company and user as the fixture's ids.

The door's posting context (`posting`, read only while the port is on) is supplier-invoice-entries.ts and
supplier-bank-match-entry.ts at f55bc8614 (both bookkeeping.delta.22), passed here positionally in the TS order, so the
first case is behind the pin until that chunk lands; without that argument all 13 scenarios already match the fixture.
The other four run the scenarios with POSTING_EVENTS shadow and strict; the posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import engine, supplier_invoice_entries
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.supplier_bank_match_entry import create_supplier_bank_match_entry
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, record_engine_call
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "supplier_payment_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
CASH_ACCOUNT = "00000000-0000-4000-8000-00000000ca01"
OPERATION = "00000000-0000-4000-8000-00000000e002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
SUPPLIER_ENTRIES_HEAD = behind_pin(
  "files",
  "src/lib/bookkeeping/supplier-invoice-entries.ts",
  "the payment generators take the door's posting context",
)


def invoice_id(index: int) -> str:
  """A stable UUID per scenario: the supplier invoice row's id."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def transaction_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000a{index + 1:04d}"


def invoice(index: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id(index),
    "user_id": USER,
    "company_id": COMPANY,
    "supplier_id": SUPPLIER,
    "arrival_number": 60 + index,
    "supplier_invoice_number": f"F-{3000 + index}",
    "invoice_date": "2026-09-01",
    "due_date": "2026-09-30",
    "received_date": "2026-09-02",
    "delivery_date": None,
    "status": "registered",
    "approved_at": None,
    "currency": "SEK",
    "exchange_rate": None,
    "exchange_rate_date": None,
    "subtotal": 1200,
    "subtotal_sek": 1200,
    "vat_amount": 300,
    "vat_amount_sek": 300,
    "total": 1500,
    "total_sek": 1500,
    "ore_rounding": None,
    "vat_treatment": "standard_25",
    "reverse_charge": False,
    "payment_reference": None,
    "paid_at": None,
    "paid_amount": 0,
    "remaining_amount": 1500,
    "is_credit_note": False,
    "credited_invoice_id": None,
    "registration_journal_entry_id": None,
    "payment_journal_entry_id": None,
    "transaction_id": None,
    "document_id": None,
    "paid_with_private_funds": False,
    "bank_entered_at": None,
    "notes": None,
    "created_at": "2026-09-02T00:00:00Z",
    "updated_at": "2026-09-02T00:00:00Z",
    **overrides,
  }


def item(sort_order: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": f"item-{sort_order}",
    "supplier_invoice_id": "unused",
    "sort_order": sort_order,
    "description": f"Rad {sort_order + 1}",
    "quantity": 1,
    "unit": "st",
    "unit_price": 0,
    "line_total": 0,
    "account_number": "6110",
    "vat_code": None,
    "vat_rate": 0.25,
    "vat_amount": 0,
    "reverse_charge_rate": None,
    "accrual_period_start": None,
    "accrual_period_end": None,
    "accrual_balance_account": None,
    "dimensions": {},
    "apply_slp": False,
    "created_at": "2026-09-02T00:00:00Z",
    **overrides,
  }


DOMESTIC_ITEMS = [
  item(0, description="Skärmar", unit_price=1000, line_total=1000, account_number="5410", vat_amount=250),
  item(1, description="Pärmar", unit_price=200, line_total=200, account_number="6110", vat_amount=50),
]

REVERSE_CHARGE_ITEMS = [
  item(0, description="Hosting", unit_price=150, line_total=150, account_number="6540", vat_rate=0, reverse_charge_rate=0.25),
  item(1, description="Support", unit_price=50, line_total=50, account_number="6550", vat_rate=0),
]

EUR_INVOICE: dict[str, Any] = {
  "currency": "EUR",
  "exchange_rate": 11.5,
  "exchange_rate_date": "2026-09-01",
  "subtotal": 200,
  "subtotal_sek": 2300,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 200,
  "total_sek": 2300,
  "remaining_amount": 200,
  "vat_treatment": "reverse_charge",
  "reverse_charge": True,
}


def bank_line(index: int, date: str, amount: float, currency: str = "SEK") -> dict[str, Any]:
  return {"id": transaction_id(index), "cash_account_id": CASH_ACCOUNT, "date": date, "amount": amount, "currency": currency}


def supplier(name: str, supplier_type: str) -> dict[str, Any]:
  return {"id": SUPPLIER, "name": name, "supplier_type": supplier_type}


def posting_context(link_basis: str, settled_amount: float, link_evidence: dict[str, Any] | None = None) -> dict[str, Any]:
  """What the door hands down for the event (read only while the port is on)."""
  return {"linkBasis": {"link_basis": link_basis, "link_evidence": link_evidence}, "settledAmount": settled_amount}


# One generator call each, as a door makes it. With `no_period` no open fiscal period covers the date, so the generator
# answers None and posts nothing.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "payment: a SEK invoice paid in full from the default account",
    "kind": "payment",
    "invoice": invoice(0),
    "payment_amount": 1500,
    "payment_date": "2026-09-28",
    "supplier_name": "Kontorsbolaget AB",
    "payment_account": "1930",
    "posting": posting_context("user_created", 1500),
  },
  {
    "name": "payment: a partial payment out of private funds (2893) with invoice dimensions",
    "kind": "payment",
    "invoice": invoice(1, default_dimensions={"6": "P100"}),
    "payment_amount": 600,
    "payment_date": "2026-09-29",
    "supplier_name": "Kontorsbolaget AB",
    "payment_account": "2893",
  },
  {
    "name": "payment: an EUR invoice cleared at the booked rate with a kursförlust",
    "kind": "payment",
    "invoice": invoice(2, **EUR_INVOICE),
    "payment_amount": 2300,
    "payment_date": "2026-10-02",
    "payment_account": "1930",
    "exchange_rate_difference": -23.5,
    "supplier_name": "Hosting GmbH",
    "posting": posting_context("agent_proposed_user_approved", 200, {"pending_operation_id": OPERATION}),
  },
  {
    "name": "payment: an EUR invoice cleared at the booked rate with a kursvinst",
    "kind": "payment",
    "invoice": invoice(3, **EUR_INVOICE),
    "payment_amount": 2300,
    "payment_date": "2026-10-03",
    "payment_account": "1930",
    "exchange_rate_difference": 12.25,
  },
  {
    "name": "payment: a matched SEK bank row with öresavrundning and a bank fee",
    "kind": "payment",
    "invoice": invoice(4, total=1499.6, total_sek=1499.6, remaining_amount=1499.6),
    "payment_amount": 1525,
    "payment_date": "2026-10-05",
    "payment_account": "1930",
    "bank_transaction": bank_line(4, "2026-10-05", -1525),
    "bank_fee_sek": 25,
    "sek_clearing_debt": 1499.6,
    "posting": posting_context("user_confirmed", 1499.6),
  },
  {
    "name": "payment: no open fiscal period, nothing posted",
    "kind": "payment",
    "invoice": invoice(5),
    "payment_amount": 1500,
    "payment_date": "2027-02-01",
    "payment_account": "1930",
    "no_period": True,
  },
  {
    "name": "cash: a domestic invoice at 25 % paid from the default account",
    "kind": "cash",
    "invoice": invoice(6, default_dimensions={"6": "P200"}),
    "items": DOMESTIC_ITEMS,
    "payment_date": "2026-09-30",
    "payment_account": "1930",
    "supplier_type": "swedish_business",
    "supplier_name": "Kontorsbolaget AB",
    "posting": posting_context("user_created", 1500),
  },
  {
    "name": "cash: an EU supplier in EUR under reverse charge, settled from a bank row",
    "kind": "cash",
    "invoice": invoice(7, **EUR_INVOICE),
    "items": REVERSE_CHARGE_ITEMS,
    "payment_date": "2026-10-06",
    "supplier_type": "eu_business",
    "payment_account": "1930",
    "settled_bank_sek": 2311.4,
    "bank_transaction": bank_line(7, "2026-10-06", -200, "EUR"),
    "posting": posting_context("user_confirmed", 200),
  },
  {
    "name": "cash: a SEK invoice settled with a whole-krona bank row and a bank fee",
    "kind": "cash",
    "invoice": invoice(8, total=1499.6, total_sek=1499.6, remaining_amount=1499.6, vat_amount=299.92, vat_amount_sek=299.92),
    "items": [
      item(0, description="Skärmar", unit_price=1199.68, line_total=1199.68, account_number="5410", vat_amount=299.92),
    ],
    "payment_date": "2026-10-07",
    "supplier_type": "swedish_business",
    "payment_account": "1930",
    "settled_bank_sek": 1500,
    "bank_transaction": bank_line(8, "2026-10-07", -1520),
    "bank_fee_sek": 20,
  },
  {
    "name": "cash: no open fiscal period, nothing posted",
    "kind": "cash",
    "invoice": invoice(9),
    "items": DOMESTIC_ITEMS,
    "payment_date": "2027-02-02",
    "payment_account": "1930",
    "supplier_type": "swedish_business",
    "no_period": True,
  },
  {
    "name": "bank match: a kontantmetoden booking of a matched row",
    "kind": "bank_match",
    "invoice": invoice(
      10,
      supplier=supplier("Kontorsbolaget AB", "swedish_business"),
      items=DOMESTIC_ITEMS,
    ),
    "booking": {"kind": "cash", "settledBankSek": 1500, "bankFeeSek": 0},
    "payment_account": "1930",
    "transaction": bank_line(10, "2026-10-08", -1500),
    "posting": posting_context("user_confirmed", 1500),
  },
  {
    "name": "bank match: a SEK clearing of a matched row names the supplier",
    "kind": "bank_match",
    "invoice": invoice(
      11,
      supplier=supplier("Kontorsbolaget AB", "swedish_business"),
    ),
    "booking": {"kind": "clearing", "paymentAmount": 1500, "sekClearingDebt": 1500, "bankFeeSek": 0},
    "payment_account": "1931",
    "transaction": bank_line(11, "2026-10-09", -1500),
    "posting": posting_context("rule_ocr_reference", 1500, {"rule_id": "payment_order:end_to_end_id", "score": 1}),
  },
  {
    "name": "bank match: an EUR clearing with a kursdifferens",
    "kind": "bank_match",
    "invoice": invoice(
      12,
      **EUR_INVOICE,
      supplier=supplier("Hosting GmbH", "eu_business"),
    ),
    "booking": {"kind": "clearing", "paymentAmount": 2300, "exchangeRateDifference": -11.4, "bankFeeSek": 0},
    "payment_account": "1930",
    "transaction": bank_line(12, "2026-10-10", -200, "EUR"),
  },
]


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  """A company whose chart of accounts sets no momskoder (the TS mocked the table empty)."""
  return await seed_company(session)


async def generate(session: AsyncSession, seeded: Seeded, scenario: dict[str, Any], *head_args: Any) -> dict[str, Any] | None:
  """One scenario's generator call; `head_args` is the door's posting context, the arguments f55bc8614 added."""
  if scenario["kind"] == "payment":
    return await supplier_invoice_entries.create_supplier_invoice_payment_entry(
      session,
      seeded.company_id,
      seeded.user_id,
      scenario["invoice"],
      scenario["payment_amount"],
      scenario["payment_date"],
      scenario.get("exchange_rate_difference"),
      scenario.get("supplier_name"),
      scenario["payment_account"],
      scenario.get("bank_transaction"),
      scenario.get("bank_fee_sek"),
      scenario.get("sek_clearing_debt"),
      *head_args,
    )
  if scenario["kind"] == "cash":
    return await supplier_invoice_entries.create_supplier_invoice_cash_entry(
      session,
      seeded.company_id,
      seeded.user_id,
      scenario["invoice"],
      scenario["items"],
      scenario["payment_date"],
      scenario["supplier_type"],
      scenario.get("supplier_name"),
      scenario["payment_account"],
      scenario.get("settled_bank_sek"),
      scenario.get("bank_transaction"),
      scenario.get("bank_fee_sek"),
      *head_args,
    )
  return await create_supplier_bank_match_entry(
    session,
    seeded.company_id,
    seeded.user_id,
    {
      "invoice": scenario["invoice"],
      "booking": scenario["booking"],
      "paymentAccount": scenario["payment_account"],
      "transaction": scenario["transaction"],
      "posting": head_args[0] if head_args else None,
    },
  )


@contextmanager
def event_inserts(connection: Any) -> Iterator[list[str]]:
  """The business_events inserts sent on the session's connection, the refused ones included."""
  seen: list[str] = []

  def on_execute(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    if re.match(r'\s*INSERT INTO (public\.)?"?business_events\b', statement, re.IGNORECASE):
      seen.append(statement)

  sa_event.listen(connection, "before_cursor_execute", on_execute)
  try:
    yield seen
  finally:
    sa_event.remove(connection, "before_cursor_execute", on_execute)


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, seeded: Seeded) -> list[dict[str, Any]]:
  fake_supplier_owner_stubs(monkeypatch)
  ids = {str(seeded.company_id): COMPANY, str(seeded.user_id): USER}
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    calls: list[list[Any]] = []

    async def find_fiscal_period(*_: Any, _no_period: bool = bool(scenario.get("no_period"))) -> str | None:
      return None if _no_period else PERIOD

    async def create_journal_entry(*args: Any, _calls: list[list[Any]] = calls, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([args[0], ids[str(args[1])], ids[str(args[2])], *args[3:], *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}", **args[3]}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    reads = [0]
    posting: Callable[[], dict[str, Any]] | None = None
    if scenario.get("posting"):

      def posting(_value: dict[str, Any] = scenario["posting"], _reads: list[int] = reads) -> dict[str, Any]:
        _reads[0] += 1
        return _value

    outcome: dict[str, Any] | None
    try:
      with event_inserts((await session.connection()).sync_connection) as inserts:
        entry = await generate(session, seeded, scenario, posting)
      outcome = {"posted": entry["id"]} if entry else None
    except BookkeepingDatabaseError:
      outcome = {"threw": "BookkeepingDatabaseError"}
    out.append(
      {
        "name": scenario["name"],
        "calls": [as_recorded(record_engine_call(c)) for c in calls],
        "outcome": outcome,
        "postingReads": reads[0],
        "eventInserts": len(inserts),
      }
    )
  return out


class TestSupplierPaymentGeneratorsEngineInput:
  @SUPPLIER_ENTRIES_HEAD
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch, session, seeded)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "outcome": r["outcome"]} for r in runs]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [r["eventInserts"] for r in runs] == [0 for _ in runs]
    # Off, the door's context is never even read.
    assert [r["postingReads"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session, seeded)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert len(run["calls"]) == len(before["calls"]), run["name"]
      # No period: nothing posted and nothing recorded.
      events = await events_of(session, event_ids(run))
      assert len(events) == len(before["calls"]), run["name"]
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        # Off, the adapter's six-argument call: the producer's four plus two undefined positions.
        assert trim_trailing_undefined(before_call)[0] == 4, run["name"]
        assert call[0] == 7, run["name"]
        assert call[1:5] == before_call[1:5], run["name"]
        # The adapter's commitMethod and rubricVersion positions, undefined as before.
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
        assert event_links_of(call) == [{"id": events[0]["id"], "role": "produced", "onFailure": "log"}], run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session, seeded)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session, seeded)
    assert [{"calls": r["calls"], "outcome": r["outcome"]} for r in refused] == [{"calls": r["calls"], "outcome": r["outcome"]} for r in off]
    # The write was tried once per posting, and refused.
    assert [r["eventInserts"] for r in refused] == [len(r["calls"]) for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_posting_before_the_engine_is_called(
    self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    for run in await run_scenarios(monkeypatch, session, seeded):
      assert run["calls"] == [], run["name"]
      if "no open fiscal period" in run["name"]:
        assert run["outcome"] is None, run["name"]
      else:
        assert run["outcome"] == {"threw": "BookkeepingDatabaseError"}, run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, seeded: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session, seeded)
    events = {r["name"]: await events_of(session, event_ids(r)) for r in runs}

    def event(prefix: str) -> dict[str, Any]:
      return next(rows for name, rows in events.items() if name.startswith(prefix))[0]

    matches(
      event("payment: a SEK invoice paid in full"),
      {
        "kind": "purchase.paid",
        "category": None,
        "occurred_on": "2026-09-28",
        "subject_type": "supplier_invoice",
        "subject_id": invoice_id(0),
        "party_type": "supplier",
        "party_id": SUPPLIER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
        "idempotency_key": None,
      },
    )
    assert re.match(r"^se\.supplier-payment-lines@", event("payment: a SEK invoice paid in full")["mapping_version"])
    # Out of private funds: what left 2893; no door context, so no settled amount.
    matches(event("payment: a partial payment out of private funds"), {"amount": None, "amount_sek": 600, "evidence": {}})
    # Kursförlust: 2440 cleared at the booked 2 300, the bank paid 2 323,50.
    matches(
      event("payment: an EUR invoice cleared at the booked rate with a kursförlust"),
      {
        "currency": "EUR",
        "amount": 200,
        "amount_sek": 2323.5,
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    matches(event("payment: an EUR invoice cleared at the booked rate with a kursvinst"), {"amount_sek": 2287.75})
    # A matched bank row: the kronor that left the bank, the 6570 fee included.
    matches(
      event("payment: a matched SEK bank row"),
      {
        "amount": 1499.6,
        "amount_sek": 1524.6,
        "evidence": {"direction": "out", "link_basis": "user_confirmed"},
      },
    )
    # Kontantmetoden books the moms the invoice states at payment.
    matches(
      event("cash: a domestic invoice at 25 %"),
      {
        "kind": "purchase.paid",
        "occurred_on": "2026-09-30",
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
      },
    )
    # Omvänd skattskyldighet: the invoice states no moms; the self-assessed pair stays in the lines.
    matches(event("cash: an EU supplier in EUR"), {"currency": "EUR", "amount": 200, "amount_sek": 2311.4, "tax_amounts": []})
    matches(event("cash: a SEK invoice settled with a whole-krona bank row"), {"amount_sek": 1520})
    matches(event("bank match: a kontantmetoden booking"), {"amount_sek": 1500, "evidence": {"direction": "out", "link_basis": "user_confirmed"}})
    matches(
      event("bank match: a SEK clearing"),
      {
        "amount_sek": 1500,
        "evidence": {"direction": "out", "link_basis": "rule_ocr_reference", "link_evidence": {"rule_id": "payment_order:end_to_end_id", "score": 1}},
      },
    )
    for rows in events.values():
      for row in rows:
        assert UUID_RE.match(row["id"])
        assert re.match(r"^se\.supplier-payment-lines@", row["mapping_version"])
