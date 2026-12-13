"""Port of src/lib/bookkeeping/__tests__/invoice-payment-entries.engine-input.test.ts (5 cases).

Posting port, step 2f-2: what the customer invoice payment generators hand the engine, recorded call by call and
compared with Accounted's committed fixture (fixtures/invoice_payment_entries.engine-input.json, copied verbatim),
taken before the producers went through the port. create_invoice_payment_journal_entry is the faktureringsmetoden
payment (the 1510 clearing) behind every mark-paid door; create_invoice_cash_entry is the kontantmetoden payment (the
sale and its moms at payment) behind mark-paid, the kontantfaktura at issue and every bank match door. Every argument
of every create_journal_entry call is recorded (record_engine_call), trailing absent ones dropped.

The door's posting context (`posting`, read only while the port is on) and the cash entry's overpayment account are
the f55bc8614 signatures of invoice-entries.ts (bookkeeping.delta.21), so the first case is behind the pin until that
chunk lands. The other four run the scenarios with POSTING_EVENTS shadow and strict; the posting port and its mode are
bookkeeping.api.18 (api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.invoice_entries import create_invoice_cash_entry, create_invoice_payment_journal_entry
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, record_engine_call, without_event_links
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "invoice_payment_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
CUSTOMER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
CASH_ACCOUNT = "00000000-0000-4000-8000-00000000d001"
OPERATION = "00000000-0000-4000-8000-00000000e002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
INVOICE_ENTRIES_HEAD = behind_pin(
  "files",
  "src/lib/bookkeeping/invoice-entries.ts",
  "createInvoicePaymentJournalEntry and createInvoiceCashEntry take the door's posting context, the cash entry its overpayment account",
)


def user_created(settled_amount: Any) -> dict[str, Any]:
  """What a door hands down for the event (read only while the port is on)."""
  return {"linkBasis": {"link_basis": "user_created", "link_evidence": None}, "settledAmount": settled_amount}


def confirmed(settled_amount: Any) -> dict[str, Any]:
  return {"linkBasis": {"link_basis": "user_confirmed", "link_evidence": None}, "settledAmount": settled_amount}


def staged(settled_amount: Any) -> dict[str, Any]:
  return {
    "linkBasis": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
    "settledAmount": settled_amount,
  }


def invoice_id(index: int) -> str:
  """A stable UUID per scenario: the invoice row's id."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def transaction_id(index: int) -> str:
  return f"00000000-0000-4000-8000-1{index + 1:011d}"


def item(index: int, sort_order: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": f"item-{index}-{sort_order}",
    "invoice_id": invoice_id(index),
    "sort_order": sort_order,
    "line_type": "product",
    "description": f"Rad {sort_order + 1}",
    "quantity": 1,
    "unit": "st",
    "unit_price": 0,
    "line_total": 0,
    "vat_rate": 25,
    "vat_amount": 0,
    "created_at": "2026-09-01T00:00:00Z",
    **overrides,
  }


def invoice(index: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id(index),
    "user_id": USER,
    "company_id": COMPANY,
    "customer_id": CUSTOMER,
    "invoice_number": f"F-{1000 + index}",
    "invoice_date": "2026-09-01",
    "due_date": "2026-09-30",
    "delivery_date": None,
    "status": "sent",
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
    "vat_rate": 25,
    "moms_ruta": "05",
    "your_reference": None,
    "our_reference": None,
    "notes": None,
    "reverse_charge_text": None,
    "credited_invoice_id": None,
    "document_type": "invoice",
    "converted_from_id": None,
    "paid_at": None,
    "paid_amount": 0,
    "remaining_amount": 1500,
    "created_at": "2026-09-01T00:00:00Z",
    "updated_at": "2026-09-01T00:00:00Z",
    "items": [item(index, 0, description="Konsulttimmar", quantity=12, unit="tim", unit_price=100, line_total=1200, vat_amount=300)],
    **overrides,
  }


def bank_row(index: int, amount: Any, date: str = "2026-09-15") -> dict[str, Any]:
  return {"id": transaction_id(index), "cash_account_id": CASH_ACCOUNT, "date": date, "amount": amount, "currency": "SEK"}


def rut_invoice(index: int) -> dict[str, Any]:
  return invoice(
    index,
    subtotal=4800,
    subtotal_sek=4800,
    vat_amount=1200,
    vat_amount_sek=1200,
    total=6000,
    total_sek=6000,
    remaining_amount=3500,
    deduction_total=2500,
    items=[
      item(
        index,
        0,
        description="Städning",
        quantity=10,
        unit="tim",
        unit_price=400,
        line_total=4000,
        vat_amount=1000,
        deduction_type="rut",
        deduction_amount=2500,
        labor_hours=10,
        work_type="STAD",
      ),
      item(index, 1, description="Material", unit_price=800, line_total=800, vat_amount=200),
    ],
  )


def eur(index: int) -> dict[str, Any]:
  return invoice(
    index,
    currency="EUR",
    exchange_rate=11.5,
    exchange_rate_date="2026-09-01",
    subtotal=200,
    subtotal_sek=2300,
    vat_amount=0,
    vat_amount_sek=0,
    total=200,
    total_sek=2300,
    remaining_amount=200,
    vat_treatment="reverse_charge",
    vat_rate=0,
    moms_ruta="39",
    reverse_charge_text="Omvänd betalningsskyldighet",
    items=[item(index, 0, description="Hosting", unit_price=200, line_total=200, vat_rate=0, vat_amount=0)],
  )


# The account a door names when the scenario does not: the fixture's 1930.
BANK_ACCOUNT = "1930"

SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "payment: an issued SEK invoice paid in full to 1930",
    "kind": "payment",
    "invoice": invoice(0),
    "payment_date": "2026-09-15",
    "customer_name": "Kund AB",
    "posting": user_created(1500),
  },
  {
    "name": "payment: a partial payment",
    "kind": "payment",
    "invoice": invoice(1),
    "payment_date": "2026-09-16",
    "customer_name": "Kund AB",
    "payment_amount": 600,
    "posting": staged(600),
  },
  {
    "name": "payment: an EUR invoice paid with a kursvinst",
    "kind": "payment",
    "invoice": eur(2),
    "payment_date": "2026-09-17",
    "exchange_rate_difference": 40,
    "customer_name": "Kunde GmbH",
    "posting": user_created(200),
  },
  {
    "name": "payment: an EUR invoice paid with a kursförlust",
    "kind": "payment",
    "invoice": eur(3),
    "payment_date": "2026-09-18",
    "exchange_rate_difference": -25.5,
    "customer_name": "Kunde GmbH",
  },
  {
    "name": "payment: a card payment settled into the PSP balance on 1686",
    "kind": "payment",
    "invoice": invoice(4),
    "payment_date": "2026-09-19",
    "customer_name": "Kund AB",
    "settlement_account_number": "1686",
  },
  {
    "name": "payment: from a bank row, with the bank booking context",
    "kind": "payment",
    "invoice": invoice(5),
    "payment_date": "2026-09-15",
    "settlement_account_number": "1940",
    "bank_transaction": bank_row(5, 1500),
    "posting": confirmed(1500),
  },
  {
    "name": "payment: a RUT invoice settles the customer share only",
    "kind": "payment",
    "invoice": rut_invoice(6),
    "payment_date": "2026-09-20",
    "customer_name": "Privatkund",
    "posting": user_created(3500),
  },
  {
    "name": "payment: the invoice dimensions ride every leg",
    "kind": "payment",
    "invoice": invoice(7, default_dimensions={"6": "P100"}),
    "payment_date": "2026-09-21",
    "customer_name": "Kund AB",
  },
  {
    "name": "payment: no open fiscal period, nothing posted",
    "kind": "payment",
    "invoice": invoice(8),
    "payment_date": "2026-09-22",
    "no_period": True,
  },
  {
    "name": "cash: kontantmetoden books the sale and its moms at payment for an aktiebolag",
    "kind": "cash",
    "invoice": invoice(9),
    "payment_date": "2026-09-15",
    "entity_type": "aktiebolag",
    "customer_name": "Kund AB",
    "posting": user_created(1500),
  },
  {
    "name": "cash: mixed rates for an enskild firma",
    "kind": "cash",
    "invoice": invoice(
      10,
      subtotal=1600,
      subtotal_sek=1600,
      vat_amount=192,
      vat_amount_sek=192,
      total=1792,
      total_sek=1792,
      remaining_amount=1792,
      items=[
        item(10, 0, description="Arbete", unit_price=600, line_total=600, vat_amount=150),
        item(10, 1, description="Mat", unit_price=200, line_total=200, vat_rate=12, vat_amount=24),
        item(10, 2, description="Böcker", unit_price=300, line_total=300, vat_rate=6, vat_amount=18),
        item(10, 3, description="Tryck", unit_price=500, line_total=500, vat_rate=0, vat_amount=0, revenue_account="3004"),
      ],
    ),
    "payment_date": "2026-09-16",
    "entity_type": "enskild_firma",
    "customer_name": "Kund AB",
  },
  {
    "name": "cash: a RUT invoice debits 1513 for the deduction",
    "kind": "cash",
    "invoice": rut_invoice(11),
    "payment_date": "2026-09-17",
    "entity_type": "aktiebolag",
    "customer_name": "Privatkund",
    "posting": user_created(3500),
  },
  {
    "name": "cash: from a bank row 40 öre short of the total, the gap on 3740",
    "kind": "cash",
    "invoice": invoice(12, total=1500.4, total_sek=1500.4, vat_amount=300.08, vat_amount_sek=300.08, subtotal=1200.32, subtotal_sek=1200.32, items=[]),
    "payment_date": "2026-09-18",
    "entity_type": "aktiebolag",
    "settlement_account_number": "1940",
    "bank_transaction": bank_row(12, 1500, "2026-09-18"),
    "posting": confirmed(1500.4),
  },
  {
    "name": "cash: from a bank row paying too much, the excess on 2420",
    "kind": "cash",
    "invoice": invoice(13),
    "payment_date": "2026-09-19",
    "entity_type": "aktiebolag",
    "customer_name": "Kund AB",
    "bank_transaction": bank_row(13, 1700, "2026-09-19"),
    "overpayment_account": "2420",
    "posting": staged(1500),
  },
  {
    "name": "cash: an EUR invoice under reverse charge",
    "kind": "cash",
    "invoice": eur(14),
    "payment_date": "2026-09-20",
    "entity_type": "aktiebolag",
    "customer_name": "Kunde GmbH",
    "posting": user_created(200),
  },
  {
    "name": "cash: no open fiscal period, nothing posted",
    "kind": "cash",
    "invoice": invoice(15),
    "payment_date": "2026-09-21",
    "entity_type": "enskild_firma",
    "no_period": True,
  },
]


def _number(value: Any) -> Any:
  if isinstance(value, Decimal):
    return float(value)
  return str(value)


def _without_absent_dimensions(value: Any) -> Any:
  """The lines' `dimensions: undefined` (no bag) is None in the port; JSON.stringify dropped the key, so it goes too."""
  if isinstance(value, dict):
    return {k: _without_absent_dimensions(v) for k, v in value.items() if not (k == "dimensions" and v is None)}
  if isinstance(value, list):
    return [_without_absent_dimensions(v) for v in value]
  return value


def _as_recorded(value: Any) -> Any:
  """A call as the TS recorded it through JSON (amounts as numbers)."""
  return _without_absent_dimensions(json.loads(json.dumps(value, default=_number, ensure_ascii=False)))


def trim_trailing_undefined(call: list[Any]) -> list[Any]:
  """A recorded call without its trailing undefined arguments (see the module docstring)."""
  args = call[1:]
  while args and args[-1] == RECORDED_UNDEFINED:
    args.pop()
  return [len(args), *args]


async def run_scenarios(monkeypatch: pytest.MonkeyPatch, session: Any = None) -> list[dict[str, Any]]:
  fake_invoice_owner_stubs(monkeypatch)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    calls: list[list[Any]] = []

    async def find_fiscal_period(*_: Any, _no_period: bool = bool(scenario.get("no_period"))) -> str | None:
      return None if _no_period else PERIOD

    async def create_journal_entry(*args: Any, _calls: list[list[Any]] = calls, _index: int = index, **kwargs: Any) -> dict[str, Any]:
      _calls.append([*args, *([kwargs] if kwargs else [])])
      return {"id": f"je-{_index}", **args[3]}

    monkeypatch.setattr(engine, "find_fiscal_period", find_fiscal_period)
    monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
    reads = [0]
    posting: Callable[[], dict[str, Any]] | None = None
    if scenario.get("posting"):

      def posting(_value: dict[str, Any] = scenario["posting"], _reads: list[int] = reads) -> dict[str, Any]:
        _reads[0] += 1
        return _value

    try:
      if scenario["kind"] == "payment":
        entry = await create_invoice_payment_journal_entry(
          session,  # type: ignore[arg-type]
          COMPANY,
          USER,
          scenario["invoice"],
          scenario["payment_date"],
          scenario.get("exchange_rate_difference"),
          scenario.get("customer_name"),
          scenario.get("payment_amount"),
          scenario.get("settlement_account_number") or BANK_ACCOUNT,
          scenario.get("bank_transaction"),
          posting,  # type: ignore[call-arg]
        )
      else:
        entry = await create_invoice_cash_entry(
          session,  # type: ignore[arg-type]
          COMPANY,
          USER,
          scenario["invoice"],
          scenario["payment_date"],
          scenario["entity_type"],
          scenario.get("customer_name"),
          scenario.get("settlement_account_number") or BANK_ACCOUNT,
          scenario.get("bank_transaction"),
          scenario.get("overpayment_account"),  # type: ignore[call-arg]
          posting,
        )
      outcome: Any = {"posted": entry["id"]} if entry else None
    except BookkeepingDatabaseError:
      outcome = {"threw": "BookkeepingDatabaseError"}
    out.append(
      {
        "name": scenario["name"],
        "calls": [_as_recorded(record_engine_call(c)) for c in calls],
        "outcome": outcome,
        "postingReads": reads[0],
      }
    )
  return out


async def events_of(session: AsyncSession, ids: list[str]) -> list[dict[str, Any]]:
  """The business_events rows with these ids, in that order, as the TS read the inserted payloads (amounts as numbers)."""
  rows = await session.execute(
    text("""
      SELECT id::text AS id, kind, category, occurred_on::text AS occurred_on, subject_type, subject_id::text AS subject_id,
             party_type, party_id::text AS party_id, currency, amount::float8 AS amount, amount_sek::float8 AS amount_sek,
             tax_amounts, evidence, pending_operation_id::text AS pending_operation_id, jurisdiction, idempotency_key,
             mapping_version
      FROM business_events WHERE id::text = ANY(:ids)
    """),
    {"ids": ids},
  )
  by_id = {row["id"]: dict(row) for row in rows.mappings().all()}
  return [by_id[i] for i in ids if i in by_id]


def _event_ids(run: dict[str, Any]) -> list[str]:
  return [link["id"] for c in run["calls"] for link in event_links_of(c)]


def matches(actual: Any, expected: Any) -> None:
  """toMatchObject: every expected key, recursively; arrays element by element and of the same length."""
  if isinstance(expected, dict):
    assert isinstance(actual, dict), (actual, expected)
    for key, value in expected.items():
      matches(actual.get(key), value)
  elif isinstance(expected, list):
    assert isinstance(actual, list) and len(actual) == len(expected), (actual, expected)
    for a, e in zip(actual, expected, strict=True):
      matches(a, e)
  else:
    assert actual == expected, (actual, expected)


class TestCustomerInvoicePaymentGeneratorsEngineInput:
  @INVOICE_ENTRIES_HEAD
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "")
    runs = await run_scenarios(monkeypatch)
    recorded = [{"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "outcome": r["outcome"]} for r in runs]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [_event_ids(r) for r in runs] == [[] for _ in runs]
    # Off, the door's context is never even read.
    assert [r["postingReads"] for r in runs] == [0 for _ in runs]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(monkeypatch, session)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert len(run["calls"]) == len(before["calls"]), run["name"]
      # No period: nothing posted and nothing recorded.
      assert len(await events_of(session, _event_ids(run))) == len(before["calls"]), run["name"]
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        # Off, the adapter's six-argument call: the producer's four plus two undefined positions.
        assert trim_trailing_undefined(before_call)[0] == 4, run["name"]
        assert call[0] == 7, run["name"]
        assert call[1:5] == before_call[1:5], run["name"]
        # The adapter's commitMethod and rubricVersion positions, undefined as before.
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
        assert without_event_links(call) == trim_trailing_undefined(before_call), run["name"]
        assert [{k: v for k, v in link.items() if k != "id"} for link in event_links_of(call)] == [{"role": "produced", "onFailure": "log"}], run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "off")
    off = await run_scenarios(monkeypatch, session)
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    refused = await run_scenarios(monkeypatch, session)
    assert [{"calls": r["calls"], "outcome": r["outcome"]} for r in refused] == [{"calls": r["calls"], "outcome": r["outcome"]} for r in off]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_with_posting_events_strict_a_refused_event_write_stops_the_posting_before_the_engine_is_called(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setenv("POSTING_EVENTS", "strict")
    for run in await run_scenarios(monkeypatch, session):
      assert run["calls"] == [], run["name"]
      if "no open fiscal period" in run["name"]:
        assert run["outcome"] is None, run["name"]
      else:
        assert run["outcome"] == {"threw": "BookkeepingDatabaseError"}, run["name"]

  @pytest.mark.needs_stub(POSTING_MODE)
  async def test_records_what_happened_in_business_terms(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_EVENTS", "shadow")
    runs = await run_scenarios(monkeypatch, session)
    events = {r["name"]: await events_of(session, _event_ids(r)) for r in runs}

    def event(prefix: str) -> dict[str, Any]:
      return next(rows for name, rows in events.items() if name.startswith(prefix))[0]

    paid = event("payment: an issued SEK invoice")
    matches(
      paid,
      {
        "kind": "sale.payment_received",
        "category": None,
        "occurred_on": "2026-09-15",
        "subject_type": "invoice",
        "subject_id": invoice_id(0),
        "party_type": "customer",
        "party_id": CUSTOMER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        # Faktureringsmetoden: the moms was the registration's.
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
        "idempotency_key": None,
      },
    )
    assert re.match(r"^se\.customer-payment-lines@", paid["mapping_version"])
    # A staged partial names its operation; the kronor are the bank leg's.
    matches(
      event("payment: a partial payment"),
      {
        "amount": 600,
        "amount_sek": 600,
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    # The debt in EUR; the kronor that arrived, the kursvinst included.
    matches(event("payment: an EUR invoice paid with a kursvinst"), {"currency": "EUR", "amount": 200, "amount_sek": 2340, "tax_amounts": []})
    # From a bank row: money in, the kronor on the row's account.
    matches(event("payment: from a bank row"), {"amount_sek": 1500, "evidence": {"direction": "in", "link_basis": "user_confirmed"}})
    # The customer's share only: the deduction stays Skatteverket's on 1513.
    matches(event("payment: a RUT invoice"), {"amount": 3500, "amount_sek": 3500, "tax_amounts": []})
    # Without a context from the door: no link basis and no debt, never a guess.
    matches(event("payment: a card payment"), {"amount": None, "amount_sek": 1500, "evidence": {}})
    matches(event("payment: the invoice dimensions"), {"amount": None, "amount_sek": 1500})

    # Kontantmetoden books the sale at payment: its moms rides along.
    cash = event("cash: kontantmetoden books the sale")
    matches(
      cash,
      {
        "kind": "sale.payment_received",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"link_basis": "user_created"},
      },
    )
    assert re.match(r"^se\.customer-payment-lines@", cash["mapping_version"])
    matches(event("cash: mixed rates"), {"amount": None, "tax_amounts": [{"tax": "vat", "amount_sek": 192}]})
    # The 1513 debit is not money that arrived: only the bank leg counts.
    matches(event("cash: a RUT invoice"), {"amount": 3500, "amount_sek": 3500, "tax_amounts": [{"amount_sek": 1200}]})
    matches(event("cash: from a bank row 40 öre short"), {"amount": 1500.4, "amount_sek": 1500, "evidence": {"direction": "in"}})
    matches(event("cash: from a bank row paying too much"), {"amount": 1500, "amount_sek": 1700, "pending_operation_id": OPERATION})
    # Reverse charge: the invoice states no moms.
    matches(event("cash: an EUR invoice"), {"currency": "EUR", "amount": 200, "amount_sek": 2300, "tax_amounts": []})
    for rows in events.values():
      for row in rows:
        assert UUID_RE.match(row["id"])
