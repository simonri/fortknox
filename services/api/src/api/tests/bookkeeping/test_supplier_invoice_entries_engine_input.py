"""Port of src/lib/bookkeeping/__tests__/supplier-invoice-entries.engine-input.test.ts (5 cases).

Posting port, step 2d: what the supplier invoice registration and credit note generators hand the engine, recorded call
by call and compared with Accounted's committed fixture (fixtures/supplier_invoice_entries.engine-input.json, copied
verbatim), taken before the producers went through the port. create_supplier_invoice_registration_entry is the one
generator behind every registration door (create, the deferred Bokför step, the inbox conversion and its staged
approval); create_supplier_credit_note_entry the one behind every credit. Every argument of every create_journal_entry
call is recorded (record_engine_call), trailing absent ones dropped, with the seeded company and user as the fixture's ids.

The door's posting context (`posting`, read only while the port is on) and the credit note's invoice_payable_sek are
supplier-invoice-entries.ts at f55bc8614 (bookkeeping.delta.22), passed here positionally in the TS order, and so is the
credit note that books the registration's own lines on the other side (the EU credit note's line order and moms texts),
so the first case is behind the pin until that chunk lands; every other scenario already matches without them. The other
four run the scenarios with POSTING_EVENTS shadow and strict; the posting port and its mode are bookkeeping.api.18
(api.bookkeeping.posting_mode is a stub), so they are needs_stub on it.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from api.bookkeeping import engine, supplier_invoice_entries
from api.bookkeeping.service import BookkeepingDatabaseError
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, event_ids, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_inserts, event_links_of, record_engine_call
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.port_manifest import behind_pin
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "supplier_invoice_entries.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"
DOCUMENT = "00000000-0000-4000-8000-00000000d001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
INBOX_ITEM = "00000000-0000-4000-8000-00000000e001"
OPERATION = "00000000-0000-4000-8000-00000000e002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
POSTING_MODE = "api.bookkeeping.posting_mode.posting_events_mode"
SUPPLIER_ENTRIES_HEAD = behind_pin(
  "files",
  "src/lib/bookkeeping/supplier-invoice-entries.ts",
  "the generators take the door's posting context, the credit note the original's payable",
)


def invoice_id(index: int) -> str:
  """A stable UUID per scenario: the supplier invoice (or credit note) row's id."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def invoice(index: int, **overrides: Any) -> dict[str, Any]:
  return {
    "id": invoice_id(index),
    "user_id": USER,
    "company_id": COMPANY,
    "supplier_id": SUPPLIER,
    "arrival_number": 40 + index,
    "supplier_invoice_number": f"F-{2000 + index}",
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

EUR_REVERSE_CHARGE: dict[str, Any] = {
  "currency": "EUR",
  "exchange_rate": 11.5,
  "subtotal": 200,
  "subtotal_sek": 2300,
  "vat_amount": 0,
  "vat_amount_sek": 0,
  "total": 200,
  "total_sek": 2300,
  "vat_treatment": "reverse_charge",
  "reverse_charge": True,
}

USER_CREATED: dict[str, Any] = {"link_basis": "user_created", "link_evidence": None}

# `posting` is what the door hands down for the event (read only while the port is on); `payable_sek` is
# createSupplierCreditNoteEntry's invoicePayableSek; with `no_period` no open fiscal period covers the date, so the
# generator answers None and posts nothing.
SCENARIOS: list[dict[str, Any]] = [
  {
    "name": "registration: domestic at 25 % with an underlag and invoice dimensions",
    "kind": "registration",
    "invoice": invoice(0, document_id=DOCUMENT, default_dimensions={"6": "P100"}),
    "items": DOMESTIC_ITEMS,
    "supplier_type": "swedish_business",
    "supplier_name": "Kontorsbolaget AB",
    "posting": {"linkBasis": USER_CREATED, "inboxItemId": INBOX_ITEM},
  },
  {
    "name": "registration: mixed rates 25 % and 12 %",
    "kind": "registration",
    "invoice": invoice(1, subtotal=1500, vat_amount=286, vat_amount_sek=286, total=1786, total_sek=1786, remaining_amount=1786),
    "items": [
      item(0, description="Konferens", unit_price=1000, line_total=1000, account_number="5810", vat_amount=250),
      item(1, description="Lunch", unit_price=300, line_total=300, account_number="5831", vat_rate=0.12, vat_amount=36),
      item(2, description="Material", unit_price=200, line_total=200, account_number="6110", vat_rate=0, vat_amount=0),
    ],
    "supplier_type": "swedish_business",
    "supplier_name": "Konferensgården AB",
  },
  {
    "name": "registration: EU supplier in EUR under reverse charge",
    "kind": "registration",
    "invoice": invoice(2, **EUR_REVERSE_CHARGE, exchange_rate_date="2026-09-01", remaining_amount=200),
    "items": REVERSE_CHARGE_ITEMS,
    "supplier_type": "eu_business",
    "supplier_name": "Hosting GmbH",
    "posting": {"linkBasis": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}},
  },
  {
    "name": "registration: särskild löneskatt on a pension premium",
    "kind": "registration",
    "invoice": invoice(3, subtotal=5000, vat_amount=0, vat_amount_sek=0, total=5000, total_sek=5000, remaining_amount=5000, vat_treatment="exempt"),
    "items": [item(0, description="Tjänstepension", unit_price=5000, line_total=5000, account_number="7412", vat_rate=0, apply_slp=True)],
    "supplier_type": "swedish_business",
    "supplier_name": "Pensionsbolaget AB",
  },
  {
    "name": "registration: a förutbetald kostnad on 1790 for a periodisering",
    "kind": "registration",
    "invoice": invoice(4, subtotal=12000, vat_amount=3000, vat_amount_sek=3000, total=15000, total_sek=15000, remaining_amount=15000),
    "items": [
      item(
        0,
        description="Licens 12 månader",
        unit_price=12000,
        line_total=12000,
        account_number="5420",
        vat_amount=3000,
        accrual_period_start="2026-09-01",
        accrual_period_end="2027-08-31",
        accrual_balance_account="1790",
      )
    ],
    "supplier_type": "swedish_business",
  },
  {
    "name": "registration: no open fiscal period, nothing posted",
    "kind": "registration",
    "invoice": invoice(5),
    "items": DOMESTIC_ITEMS,
    "supplier_type": "swedish_business",
    "no_period": True,
  },
  {
    "name": "credit note: domestic, held to the original payable",
    "kind": "credit_note",
    "invoice": invoice(
      6,
      supplier_invoice_number="KF-2006",
      invoice_date="2026-09-20",
      status="credited",
      is_credit_note=True,
      credited_invoice_id=invoice_id(0),
      remaining_amount=0,
      document_id=DOCUMENT,
    ),
    "items": DOMESTIC_ITEMS,
    "supplier_type": "swedish_business",
    "supplier_name": "Kontorsbolaget AB",
    "payable_sek": 1500,
    "posting": {"linkBasis": USER_CREATED},
  },
  {
    "name": "credit note: EU supplier in EUR under reverse charge",
    "kind": "credit_note",
    "invoice": invoice(
      7,
      **EUR_REVERSE_CHARGE,
      supplier_invoice_number="KF-EU-7",
      invoice_date="2026-09-22",
      status="credited",
      is_credit_note=True,
      credited_invoice_id=invoice_id(2),
      remaining_amount=0,
    ),
    "items": REVERSE_CHARGE_ITEMS,
    "supplier_type": "eu_business",
    "supplier_name": "Hosting GmbH",
    "payable_sek": 2300,
  },
  {
    "name": "credit note: no open fiscal period, nothing posted",
    "kind": "credit_note",
    "invoice": invoice(8, is_credit_note=True, status="credited", credited_invoice_id=invoice_id(1)),
    "items": DOMESTIC_ITEMS,
    "supplier_type": "swedish_business",
    "no_period": True,
  },
]


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> Seeded:
  """A company whose chart of accounts sets no momskoder (the TS mocked the table empty)."""
  return await seed_company(session)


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

    generate: Callable[..., Any]
    if scenario["kind"] == "registration":
      generate, head_args = supplier_invoice_entries.create_supplier_invoice_registration_entry, [posting]
    else:
      generate, head_args = supplier_invoice_entries.create_supplier_credit_note_entry, [scenario.get("payable_sek"), posting]
    outcome: dict[str, Any] | None
    try:
      with event_inserts((await session.connection()).sync_connection) as inserts:
        entry = await generate(
          session,
          seeded.company_id,
          seeded.user_id,
          scenario["invoice"],
          scenario["items"],
          scenario["supplier_type"],
          scenario.get("supplier_name"),
          *head_args,
        )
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


class TestSupplierInvoiceGeneratorsEngineInput:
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

    domestic = event("registration: domestic at 25 %")
    matches(
      domestic,
      {
        "kind": "purchase.registered",
        "category": None,
        "occurred_on": "2026-09-01",
        "subject_type": "supplier_invoice",
        "subject_id": invoice_id(0),
        "party_type": "supplier",
        "party_id": SUPPLIER,
        "currency": "SEK",
        "amount": 1500,
        "amount_sek": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"document_id": DOCUMENT, "inbox_item_id": INBOX_ITEM, "link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
        "idempotency_key": f"purchase.registered:supplier_invoice:{invoice_id(0)}",
      },
    )
    assert re.match(r"^se\.supplier-invoice-lines@", domestic["mapping_version"])
    matches(event("registration: mixed rates"), {"amount": 1786, "tax_amounts": [{"tax": "vat", "amount_sek": 286}]})
    # Omvänd skattskyldighet: the invoice states no moms; the staged approval names its operation.
    matches(
      event("registration: EU supplier"),
      {
        "currency": "EUR",
        "amount": 200,
        "amount_sek": 2300,
        "tax_amounts": [],
        "evidence": {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}},
        "pending_operation_id": OPERATION,
      },
    )
    matches(
      event("credit note: domestic"),
      {
        "kind": "purchase.credited",
        "occurred_on": "2026-09-20",
        "subject_type": "supplier_invoice",
        "subject_id": invoice_id(6),
        "party_id": SUPPLIER,
        "amount": 1500,
        "tax_amounts": [{"tax": "vat", "treatment": "standard_25", "amount_sek": 300}],
        "evidence": {"document_id": DOCUMENT, "link_basis": "user_created"},
        "idempotency_key": None,
      },
    )
    matches(event("credit note: EU supplier"), {"kind": "purchase.credited", "currency": "EUR", "amount_sek": 2300, "tax_amounts": []})
    # Without a context from the door the evidence has no link basis, never a guess.
    assert event("registration: särskild löneskatt")["evidence"] == {}
    for rows in events.values():
      for row in rows:
        assert UUID_RE.match(row["id"])
