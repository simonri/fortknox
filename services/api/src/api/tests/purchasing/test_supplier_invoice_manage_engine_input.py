"""Port of src/lib/supplier-invoices/__tests__/manage.engine-input.test.ts (5 cases).

Posting port, step 2d: what "Ångra kreditering" (uncredit_supplier_invoice) hands the engine, recorded call by call and
compared with Accounted's committed fixture (fixtures/supplier_invoice_manage.engine-input.json, copied verbatim), taken
before the producer went through the port. The credit note's verifikat is cancelled with reverse_entry; a verifikat an
earlier attempt reversed is skipped, and a credit note without a verifikat posts nothing.

The credited original, its credit note and the credit note's verifikat are rows and only engine.reverse_entry is replaced.
The verifikat's own id is recorded as the TS's; the storno the TS answered with a made-up id is another posted verifikat.
A refused event is a trigger that refuses the business_events insert. Each scenario runs in a savepoint of its own. The
event of a storno the engine refuses rolls back with that storno (the TS kept it, linked to nothing; DECISIONS
bookkeeping.api.18), so the scenario of an already reversed verifikat links an event that is gone.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import engine
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.service import CannotReverseNonPostedError
from api.models.user import User
from api.settings import settings
from api.supplier_invoices.manage import uncredit_supplier_invoice
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches
from api.tests.fixtures.engine_input import event_links_of, record_engine_call
from api.tests.purchasing.si_fakes import insert_si, insert_supplier
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

log = structlog.get_logger("test")
FIXTURE = Path(__file__).parent / "fixtures" / "supplier_invoice_manage.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
SUPPLIER = "00000000-0000-4000-8000-00000000b001"

# The credit note's verifikat, by scenario name: posted, already reversed by an earlier attempt, or none (kontantmetoden).
SCENARIOS: list[tuple[str, str]] = [
  ("a credit note with a posted verifikat: storno of it", "posted"),
  ("a credit note whose verifikat an earlier attempt reversed: the storno is skipped", "reversed"),
  ("a credit note without a verifikat: nothing to cancel", "none"),
]


def invoice_id(index: int) -> str:
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def credit_note_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000c{index + 1:04d}"


def credit_entry_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000e{index + 1:04d}"


async def run_scenario(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, index: int, name: str, credit_entry: str
) -> dict[str, Any]:
  await insert_supplier(session, company, user.id, supplier_id=SUPPLIER, name="Kontorsbolaget AB")
  shared: dict[str, Any] = {"supplier_id": SUPPLIER, "status": "credited", "total": 1500, "remaining_amount": 0, "due_date": date(2099, 12, 31)}
  await insert_si(session, company, user.id, id=invoice_id(index), registration_journal_entry_id=await posted_entry(session, company, user), **shared)
  ids = {str(company): COMPANY, str(user.id): USER}
  entry_id: UUID | None = None
  if credit_entry != "none":
    entry_id = await posted_entry(session, company, user)
    ids[str(entry_id)] = credit_entry_id(index)
  await insert_si(
    session,
    company,
    user.id,
    id=credit_note_id(index),
    supplier_invoice_number="KREDIT-LF-001",
    is_credit_note=True,
    credited_invoice_id=invoice_id(index),
    registration_journal_entry_id=entry_id,
    **shared,
  )
  reversals: list[list[Any]] = []

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    reversals.append([*args, *([kwargs] if kwargs else [])])
    if credit_entry == "reversed":
      raise CannotReverseNonPostedError("reversed")
    return {"id": f"storno-{ids[str(args[3])]}", "status": "posted"}

  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)

  result = await uncredit_supplier_invoice(OperationContext(session=session, company_id=company, user_id=user.id, log=log), invoice_id(index))
  outcome = (
    {"ok": True, "reversal_entry_id": result.data["reversal_entry_id"], "reversed_credit_note_id": result.data["reversed_credit_note_id"]}
    if result.ok
    else {"ok": False, "code": result.code}
  )
  calls = [[ids.get(str(v), v) if isinstance(v, str | UUID) else v for v in as_recorded(record_engine_call(c))] for c in reversals]
  linked = [link["id"] for call in calls for link in event_links_of(call)]
  stored = (await session.execute(text("SELECT count(*) FROM business_events WHERE company_id = :c"), {"c": company})).scalar_one()
  kept = [] if credit_entry == "reversed" else linked
  assert stored == len(kept), name
  return {"name": name, "calls": calls, "outcome": outcome, "events": await events_of(session, kept)}


async def run_scenarios(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  out: list[dict[str, Any]] = []
  for index, (name, credit_entry) in enumerate(SCENARIOS):
    savepoint = await session.begin_nested()
    out.append(await run_scenario(session, company, user, monkeypatch, index, name, credit_entry))
    await savepoint.rollback()
  return out


def shape(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{k: r[k] for k in ("name", "calls", "outcome")} for r in runs]


class TestSupplierInvoiceUncreditEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, company, user, monkeypatch)
    assert shape(runs) == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in runs for event in r["events"]] == []

  async def test_with_posting_events_shadow_reverses_with_the_same_call_plus_only_the_event_link(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, company, user, monkeypatch)
    for run, before in zip(shadow, off, strict=True):
      name = run["name"]
      assert run["outcome"] == before["outcome"], name
      assert len(run["calls"]) == len(before["calls"]), name
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        assert (before_call[0], call[0]) == (4, 6), name
        assert call[1:5] == before_call[1:5], name
        assert call[5] is None, name
        assert call[6] == {"businessEvent": {"id": call[6]["businessEvent"]["id"], "role": "reversal", "onFailure": "log"}}, name
    assert [[link["id"] for call in run["calls"] for link in event_links_of(call)] for run in (shadow[0], shadow[2])] == [[shadow[0]["events"][0]["id"]], []]

  async def test_with_posting_events_shadow_a_refused_event_write_still_reverses_with_exactly_the_off_call(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert shape(await run_scenarios(session, company, user, monkeypatch)) == shape(off)

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_uncredit_before_the_storno(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, company, user, monkeypatch):
      assert run["calls"] == [], run["name"]
      if "without a verifikat" in run["name"]:
        assert run["outcome"]["ok"] is True, run["name"]
      else:
        assert run["outcome"] == {"ok": False, "code": "SI_UNCREDIT_FAILED"}, run["name"]

  async def test_records_what_happened_in_business_terms_a_storno_of_the_credit_note_no_party_no_amount(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, company, user, monkeypatch)
    recorded = runs[0]["events"][0]
    matches(
      recorded,
      {
        "kind": "ledger.storno",
        "category": None,
        "subject_type": "supplier_invoice",
        "subject_id": credit_note_id(0),
        "party_type": None,
        "party_id": None,
        "currency": None,
        "amount": None,
        "amount_sek": None,
        "tax_amounts": [],
        "evidence": {"link_basis": "user_created"},
        "mapping_version": None,
        "jurisdiction": "SE",
        "idempotency_key": None,
      },
    )
    assert date.fromisoformat(recorded["occurred_on"])
