"""Port of src/lib/bookkeeping/__tests__/invoice-entries.engine-input.test.ts (5 cases).

Posting port, step 2f: what the customer invoice registration and credit note generators hand the engine, recorded
call by call and compared with Accounted's committed fixture (fixtures/invoice_entries.engine-input.json, copied
verbatim), taken before the producers went through the port. create_invoice_journal_entry is the one generator behind
every registration door; create_credit_note_journal_entry the one behind every kreditfaktura. Every argument of every
create_journal_entry call is recorded (record_engine_call), trailing absent ones dropped.

The door's posting context (`posting`, read only while the port is on) is the f55bc8614 signature of
invoice-entries.ts (bookkeeping.delta.21), so the first case is behind the pin until that chunk lands. The other four
run the scenarios with POSTING_EVENTS shadow and strict; the posting port and its mode are bookkeeping.api.18
(api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from api.bookkeeping import engine
from api.bookkeeping.invoice_entries import create_credit_note_journal_entry, create_invoice_journal_entry
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, record_engine_call, without_event_links
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "invoice_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
CUSTOMER = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
OPERATION = "00000000-0000-4000-8000-00000000e002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
INVOICE_ENTRIES_HEAD = behind_pin(
  "files", "src/lib/bookkeeping/invoice-entries.ts", "createInvoiceJournalEntry and createCreditNoteJournalEntry take the door's posting context"
)


def invoice_id(index: int) -> str:
  """A stable UUID per scenario: the invoice (or credit note) row's id."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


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


def _neg(n: Any) -> Any:
  return n if n is None else -abs(n)


def negate(source: dict[str, Any], **overrides: Any) -> dict[str, Any]:
  """Every amount of an invoice negated, as buildCreditNoteItem and buildCreditNoteFields copy them."""
  return {
    **source,
    "subtotal": _neg(source["subtotal"]),
    "subtotal_sek": _neg(source.get("subtotal_sek")),
    "vat_amount": _neg(source["vat_amount"]),
    "vat_amount_sek": _neg(source.get("vat_amount_sek")),
    "total": _neg(source["total"]),
    "total_sek": _neg(source.get("total_sek")),
    "remaining_amount": 0,
    "items": [
      {**row, "unit_price": -abs(row["unit_price"]), "line_total": -abs(row["line_total"]), "vat_amount": -abs(row["vat_amount"])}
      for row in source.get("items") or []
    ],
    **overrides,
  }


def rut_items(index: int) -> list[dict[str, Any]]:
  return [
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
  ]


CUSTOM_LINES = [
  {"account_number": "1510", "debit_amount": 1500, "credit_amount": 0, "line_description": "Faktura F-1005"},
  {"account_number": "3041", "debit_amount": 0, "credit_amount": 1200, "line_description": "Konsulttjänster"},
  {"account_number": "2611", "debit_amount": 0, "credit_amount": 300, "line_description": "Utgående moms 25 %"},
]

USER_CREATED = {"linkBasis": {"link_basis": "user_created", "link_evidence": None}}
STAGED = {"linkBasis": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}}

EUR_INVOICE = invoice(
  2,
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
  items=[item(2, 0, description="Hosting", unit_price=200, line_total=200, vat_rate=0, vat_amount=0)],
)

RUT_INVOICE = invoice(
  4,
  subtotal=4800,
  subtotal_sek=4800,
  vat_amount=1200,
  vat_amount_sek=1200,
  total=6000,
  total_sek=6000,
  remaining_amount=3500,
  deduction_total=2500,
  items=rut_items(4),
)

SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "registration: domestic at 25 % for an aktiebolag, with invoice dimensions",
    "kind": "registration",
    "invoice": invoice(0, default_dimensions={"6": "P100"}),
    "entity_type": "aktiebolag",
    "customer_name": "Kund AB",
    "posting": USER_CREATED,
  },
  {
    "name": "registration: mixed rates 25 %, 12 % and 6 % for an enskild firma",
    "kind": "registration",
    "invoice": invoice(
      1,
      subtotal=1600,
      subtotal_sek=1600,
      vat_amount=192,
      vat_amount_sek=192,
      total=1792,
      total_sek=1792,
      remaining_amount=1792,
      items=[
        item(1, 0, description="Arbete", unit_price=600, line_total=600, vat_amount=150),
        item(1, 1, description="Mat", unit_price=200, line_total=200, vat_rate=12, vat_amount=24),
        item(1, 2, description="Böcker", unit_price=300, line_total=300, vat_rate=6, vat_amount=18),
        item(1, 3, description="Tryck", unit_price=500, line_total=500, vat_rate=0, vat_amount=0, revenue_account="3004"),
        item(1, 4, description="Tack för uppdraget", line_type="text", unit_price=0, line_total=0, vat_rate=0, vat_amount=0),
      ],
    ),
    "entity_type": "enskild_firma",
    "customer_name": "Kund AB",
  },
  {
    "name": "registration: EU business customer in EUR under reverse charge",
    "kind": "registration",
    "invoice": EUR_INVOICE,
    "entity_type": "aktiebolag",
    "customer_name": "Kunde GmbH",
    "posting": STAGED,
  },
  {
    "name": "registration: a periodisering defers the revenue to 2970",
    "kind": "registration",
    "invoice": invoice(
      3,
      subtotal=12000,
      subtotal_sek=12000,
      vat_amount=3000,
      vat_amount_sek=3000,
      total=15000,
      total_sek=15000,
      remaining_amount=15000,
      items=[
        item(
          3,
          0,
          description="Support 12 månader",
          unit_price=12000,
          line_total=12000,
          vat_amount=3000,
          accrual_period_start="2026-09-01",
          accrual_period_end="2027-08-31",
          accrual_balance_account="2970",
        )
      ],
    ),
    "entity_type": "aktiebolag",
  },
  {
    "name": "registration: a RUT invoice splits the receivable over 1510 and 1513",
    "kind": "registration",
    "invoice": RUT_INVOICE,
    "entity_type": "aktiebolag",
    "customer_name": "Privatkund",
    "posting": USER_CREATED,
  },
  {
    "name": "registration: the send dialog's user-edited lines are booked verbatim",
    "kind": "registration",
    "invoice": invoice(5),
    "entity_type": "aktiebolag",
    "customer_name": "Kund AB",
    "options": {"customLines": CUSTOM_LINES},
    "posting": USER_CREATED,
  },
  {
    "name": "registration: a received självfaktura books under the counterparty's number",
    "kind": "registration",
    "invoice": invoice(6, invoice_number=None, is_self_billed=True, external_invoice_number="SF-77"),
    "entity_type": "aktiebolag",
    "customer_name": "Uppdragsgivaren AB",
    "options": {"descriptionPrefix": "Självfaktura", "numberOverride": "SF-77"},
    "posting": USER_CREATED,
  },
  {
    "name": "registration: no open fiscal period, nothing posted",
    "kind": "registration",
    "invoice": invoice(7),
    "entity_type": "aktiebolag",
    "no_period": True,
  },
  {
    "name": "credit note: domestic, pointing back at the original verifikat",
    "kind": "credit_note",
    "invoice": negate(invoice(8), invoice_number="KR-F-1000", invoice_date="2026-09-20", credited_invoice_id=invoice_id(0)),
    "entity_type": "aktiebolag",
    "customer_name": "Kund AB",
    "original_voucher_ref": "B-12",
    "posting": STAGED,
  },
  {
    "name": "credit note: a RUT invoice credited back over 1510 and 1513",
    "kind": "credit_note",
    "invoice": negate(RUT_INVOICE, id=invoice_id(9), invoice_number="KR-F-1004", invoice_date="2026-09-21", credited_invoice_id=invoice_id(4)),
    "entity_type": "aktiebolag",
    "customer_name": "Privatkund",
    "original_voucher_ref": "B-14",
    "posting": USER_CREATED,
  },
  {
    "name": "credit note: EU business customer in EUR under reverse charge",
    "kind": "credit_note",
    "invoice": negate(EUR_INVOICE, id=invoice_id(10), invoice_number="KR-F-1002", invoice_date="2026-09-22", credited_invoice_id=invoice_id(2)),
    "entity_type": "aktiebolag",
    "customer_name": "Kunde GmbH",
  },
  {
    "name": "credit note: no open fiscal period, nothing posted",
    "kind": "credit_note",
    "invoice": negate(invoice(11), invoice_number="KR-F-1011", credited_invoice_id=invoice_id(7)),
    "entity_type": "aktiebolag",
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
      if scenario["kind"] == "registration":
        entry = await create_invoice_journal_entry(
          session,  # type: ignore[arg-type]
          COMPANY,
          USER,
          scenario["invoice"],
          scenario["entity_type"],
          scenario.get("customer_name"),
          {**scenario.get("options", {}), "posting": posting},
        )
      else:
        entry = await create_credit_note_journal_entry(
          session,  # type: ignore[arg-type]
          COMPANY,
          USER,
          scenario["invoice"],
          scenario["entity_type"],
          scenario.get("customer_name"),
          scenario.get("original_voucher_ref"),
          posting,  # type: ignore[call-arg]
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


class TestCustomerInvoiceGeneratorsEngineInput:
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

    domestic = event("registration: domestic at 25 %")
    matches(
      domestic,
      {
        "kind": "sale.invoiced",
        "category": None,
        "occurred_on": "2026-09-01",
        "subject_type": "invoice",
        "subject_id": invoice_id(0),
        "party_type": "customer",
        "party_id": CUSTOMER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
        "idempotency_key": f"sale.invoiced:invoice:{invoice_id(0)}",
      },
    )
    assert re.match(r"^se\.customer-invoice-lines@", domestic["mapping_version"])
    matches(event("registration: mixed rates"), {"amount": 1792, "tax_amounts": [{"tax": "vat", "amount_sek": 192}]})
    # Omvänd betalningsskyldighet: the invoice states no moms; the staged approval names its operation.
    matches(
      event("registration: EU business customer"),
      {
        "currency": "EUR",
        "amount": 200,
        "amount_sek": 2300,
        "tax_amounts": [],
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    # The whole sale, the 1513 share included: who pays which part stays in the lines.
    matches(event("registration: a RUT invoice"), {"amount": 6000, "amount_sek": 6000, "tax_amounts": [{"amount_sek": 1200}]})
    # User-edited lines were written by a person: no rule version.
    matches(event("registration: the send dialog"), {"kind": "sale.invoiced", "mapping_version": None})
    # A SEK invoice without its *_sek twins (a received självfaktura) is its own SEK figure.
    matches(event("registration: a received självfaktura"), {"amount_sek": 1500, "tax_amounts": [{"amount_sek": 300}]})
    credit = event("credit note: domestic")
    matches(
      credit,
      {
        "kind": "sale.credited",
        "occurred_on": "2026-09-20",
        "subject_type": "invoice",
        "subject_id": invoice_id(8),
        "party_id": CUSTOMER,
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"link_basis": "agent_proposed_user_approved"},
        "pending_operation_id": OPERATION,
        "idempotency_key": f"sale.credited:invoice:{invoice_id(8)}",
      },
    )
    assert re.match(r"^se\.customer-invoice-lines@", credit["mapping_version"])
    matches(event("credit note: a RUT invoice"), {"kind": "sale.credited", "amount": 6000, "tax_amounts": [{"amount_sek": 1200}]})
    matches(event("credit note: EU business customer"), {"kind": "sale.credited", "currency": "EUR", "amount": 200, "amount_sek": 2300, "tax_amounts": []})
    # Without a context from the door the evidence has no link basis, never a guess.
    assert event("registration: a periodisering")["evidence"] == {}
    for rows in events.values():
      for row in rows:
        assert UUID_RE.match(row["id"])
    assert (await session.execute(text("SELECT count(*) FROM business_events WHERE company_id = CAST(:c AS uuid)"), {"c": COMPANY})).scalar_one() > 0
