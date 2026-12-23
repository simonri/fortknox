"""Port of book-direct.engine-input.test.ts (5 cases, src/extensions/general/invoice-inbox/__tests__).

Posting port, step 2e: what the inbox book-direct door (POST /items/:id/book-direct, an underlag booked straight to a
verifikat on the person's own rows) hands the engine, recorded call by call and compared with Accounted's committed
fixture (fixtures/book_direct.engine-input.json, copied verbatim), taken before the door went through the port. The
verifikat is the bank line's when the caller names one, else the inbox item's; when the bank line cannot be pointed at
it, or another booking claimed the item first, it is reversed with a storno.

The rows are real and only the engine is replaced: its create_journal_entry answers a posted verifikat of the company
(the links' foreign keys), recorded as the TS's je-<index>, and the lost races are another booking's writes made while the
verifikat is posted. Each scenario runs in a savepoint of its own, so a second run starts from the same rows.

The door posts through the posting port in bookInboxItemDirectly, agent's module, so the cases wait for that stub.
"""

import datetime as dt
import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.agent import service as agent
from api.bookkeeping import engine
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, insert_document, insert_inbox_item, insert_transaction, replica
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches, trim_trailing_undefined
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_links_of, left_out, record_engine_call
from api.tests.purchasing.inbox_harness import body_of, make_ctx, make_request, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.agent.service.book_inbox_item_directly")]

FIXTURE = Path(__file__).parent / "fixtures" / "book_direct.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
CASH_ACCOUNT = "00000000-0000-4000-8000-00000000ca01"


def item_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000b{index + 1:04d}"


def document_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000d{index + 1:04d}"


def transaction_id(index: int) -> str:
  return f"00000000-0000-4000-8000-0000000a{index + 1:04d}"


RECEIPT_LINES = [
  {"account_number": "6540", "debit_amount": 79.2, "credit_amount": 0},
  {"account_number": "2641", "debit_amount": 19.8, "credit_amount": 0},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 99},
]

# `body_transaction`: the caller names the bank row; `matched_transaction`: the item was already matched to it;
# `link_lost`: the bank line link loses to a concurrent booking; `claim_lost`: another booking claimed the item first.
SCENARIOS: list[dict[str, Any]] = [
  {"name": "a receipt without a bank row books the inbox item", "notes": "Deltagare: Anna, Per. Syfte: kundmöte"},
  {"name": "a receipt booked against the bank row the caller names", "body_transaction": True},
  {"name": "a receipt whose item is already matched to a bank row", "matched_transaction": True},
  {"name": "the bank line link loses to a concurrent booking: the verifikat is reversed", "body_transaction": True, "link_lost": True},
  {"name": "another booking claimed the item first: the verifikat is reversed", "claim_lost": True},
]


async def seed(session: AsyncSession, company: UUID, user: User, index: int, scenario: dict[str, Any]) -> None:
  document = await insert_document(session, company, user.id)
  await session.execute(text("UPDATE document_attachments SET id = :new WHERE id = :old"), {"new": document_id(index), "old": document})
  if scenario.get("body_transaction") or scenario.get("matched_transaction"):
    await insert_cash_account(session, company, id=CASH_ACCOUNT)
    await insert_transaction(session, company, user.id, id=transaction_id(index), cash_account_id=UUID(CASH_ACCOUNT), amount=-99, tx_date=dt.date(2026, 9, 20))
  await insert_inbox_item(
    session,
    company,
    user.id,
    id=item_id(index),
    document_id=document_id(index),
    matched_transaction_id=transaction_id(index) if scenario.get("matched_transaction") else None,
    extracted_data=json.dumps({"totals": {"total": 99}, "invoice": {"currency": "SEK"}}),
  )


async def run_scenario(
  session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, index: int, scenario: dict[str, Any]
) -> dict[str, Any]:
  await seed(session, company, user, index, scenario)
  ids = {str(company): COMPANY, str(user.id): USER}
  calls: list[list[Any]] = []
  reversals: list[list[Any]] = []

  async def lose_to_another_booking() -> None:
    lost = (
      ("transactions", "journal_entry_id", transaction_id(index))
      if scenario.get("link_lost")
      else ("invoice_inbox_items", "created_journal_entry_id", item_id(index))
    )
    winner = await posted_entry(session, company, user)
    async with replica(session):
      await session.execute(text(f"UPDATE {lost[0]} SET {lost[1]} = :je WHERE id = :id"), {"je": winner, "id": lost[2]})

  async def create_journal_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    calls.append([args[0], ids[str(args[1])], ids[str(args[2])], args[3], *left_out(args)[4:], *([kwargs] if kwargs else [])])
    entry_id = str(await posted_entry(session, company, user))
    ids[entry_id] = f"je-{index}"
    if scenario.get("link_lost") or scenario.get("claim_lost"):
      await lose_to_another_booking()
    return {**args[3], "id": entry_id}

  async def reverse_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
    reversals.append([args[0], *(ids[str(a)] for a in args[1:4]), *left_out(args)[4:], *([kwargs] if kwargs else [])])
    return {"id": f"storno-{ids[str(args[3])]}", "status": "posted"}

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)

  body = {
    "fiscal_period_id": PERIOD,
    "entry_date": "2026-09-20",
    "description": "Kvitto från Spotify",
    "lines": RECEIPT_LINES,
    **({"transaction_id": transaction_id(index)} if scenario.get("body_transaction") else {}),
    **({"notes": scenario["notes"]} if "notes" in scenario else {}),
  }
  ctx, _, _ = make_ctx(session, company, user.id)
  response = await route("POST", "/items/:id/book-direct")(
    make_request("POST", f"/items/{item_id(index)}/book-direct", body, query={"_id": item_id(index)}), ctx
  )
  answer = body_of(response)
  error = answer.get("error")
  # The storno's event is written after the booking's: in one transaction both carry the same created_at.
  event_ids = (
    await session.execute(text("SELECT id::text FROM business_events WHERE company_id = :c ORDER BY (kind = 'ledger.storno')"), {"c": company})
  ).scalars()
  return {
    "name": scenario["name"],
    "calls": [as_recorded(record_engine_call(c)) for c in calls],
    "reversals": [as_recorded(record_engine_call(c)) for c in reversals],
    "outcome": {
      "status": response.status_code,
      "journal_entry_id": ids.get(((answer.get("data") or {}).get("journal_entry") or {}).get("id")),
      "error": error.get("code") if isinstance(error, dict) else error,
    },
    "events": await events_of(session, list(event_ids)),
  }


async def run_scenarios(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  async def nothing(*_args: Any, **_kwargs: Any) -> None:
    return None

  async def snapshot_suggestions(_session: Any, company_id: Any, _transaction_ids: Any) -> dict[str, Any]:
    return {"companyId": str(company_id), "byTransaction": {}}

  async def no_receipt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    return {"status": "no_receipt"}

  monkeypatch.setattr(agent, "record_inbox_decision", nothing)
  monkeypatch.setattr(agent, "record_decisions", nothing, raising=False)
  monkeypatch.setattr(agent, "snapshot_suggestions", snapshot_suggestions, raising=False)
  # The item came alone: no other half to refuse for, no receipt to bring along.
  monkeypatch.setattr(agent, "refuse_when_pair_booked", nothing, raising=False)
  monkeypatch.setattr(agent, "follow_paired_receipt", no_receipt, raising=False)
  out: list[dict[str, Any]] = []
  for index, scenario in enumerate(SCENARIOS):
    savepoint = await session.begin_nested()
    out.append(await run_scenario(session, company, user, monkeypatch, index, scenario))
    await savepoint.rollback()
  return out


class TestInboxBookDirectEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    runs = await run_scenarios(session, company, user, monkeypatch)
    recorded = [
      {"name": r["name"], "calls": [trim_trailing_undefined(c) for c in r["calls"]], "reversals": r["reversals"], "outcome": r["outcome"]} for r in runs
    ]
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in runs for event in r["events"]] == []

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = await run_scenarios(session, company, user, monkeypatch)
    for run, before in zip(shadow, off, strict=True):
      assert run["outcome"] == before["outcome"], run["name"]
      assert len(run["events"]) == len(before["calls"]) + len(before["reversals"]), run["name"]
      for call, before_call in zip(run["calls"], before["calls"], strict=True):
        assert trim_trailing_undefined(before_call)[0] == 4, run["name"]
        assert call[0] == 7, run["name"]
        assert call[1:5] == before_call[1:5], run["name"]
        assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
        assert event_links_of(call) == [{"id": run["events"][0]["id"], "role": "produced", "onFailure": "log"}], run["name"]
      for reversal, before_reversal in zip(run["reversals"], before["reversals"], strict=True):
        assert before_reversal[0] == 4, run["name"]
        assert reversal[0] == 6, run["name"]
        assert reversal[1:5] == before_reversal[1:5], run["name"]
        assert reversal[5] == RECORDED_UNDEFINED, run["name"]
        assert event_links_of(reversal) == [{"id": run["events"][1]["id"], "role": "reversal", "onFailure": "log"}], run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_books_and_reverses_with_exactly_the_off_calls(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = await run_scenarios(session, company, user, monkeypatch)
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    assert await run_scenarios(session, company, user, monkeypatch) == off

  async def test_with_posting_events_strict_a_refused_event_write_stops_the_booking_before_the_engine_is_called(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await refuse_writes(session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "strict")
    for run in await run_scenarios(session, company, user, monkeypatch):
      assert run["calls"] == [], run["name"]
      assert run["reversals"] == [], run["name"]
      assert run["outcome"]["status"] >= 400, run["name"]

  async def test_records_what_happened_in_business_terms_the_kind_the_source_type_names(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    runs = await run_scenarios(session, company, user, monkeypatch)

    def events(prefix: str) -> list[dict[str, Any]]:
      return next(r["events"] for r in runs if r["name"].startswith(prefix))

    matches(
      events("a receipt without a bank row")[0],
      {
        "kind": "purchase.document_booked",
        "category": None,
        "occurred_on": "2026-09-20",
        "subject_type": "inbox_item",
        "subject_id": item_id(0),
        "party_type": None,
        "currency": None,
        "amount": None,
        "amount_sek": None,
        "tax_amounts": [],
        "evidence": {"document_id": document_id(0), "inbox_item_id": item_id(0), "link_basis": "user_created"},
        "mapping_version": None,
        "jurisdiction": "SE",
      },
    )
    matches(
      events("a receipt booked against the bank row the caller names")[0],
      {
        "kind": "bank.categorized",
        "category": None,
        "occurred_on": "2026-09-20",
        "subject_type": "transaction",
        "subject_id": transaction_id(1),
        "currency": "SEK",
        "amount": 99,
        "amount_sek": 99,
        "evidence": {"direction": "out", "document_id": document_id(1), "inbox_item_id": item_id(1), "link_basis": "user_created"},
        "mapping_version": None,
      },
    )
    # Matched before, but the caller named no bank row: the verifikat is the inbox item's.
    matches(events("a receipt whose item is already matched")[0], {"kind": "purchase.document_booked", "subject_id": item_id(2)})
    link_booked, link_storno = events("the bank line link loses")
    matches(link_booked, {"kind": "bank.categorized", "subject_id": transaction_id(3)})
    matches(
      link_storno,
      {"kind": "ledger.storno", "subject_type": "transaction", "subject_id": transaction_id(3), "evidence": {"link_basis": "system_derived"}},
    )
    claim_booked, claim_storno = events("another booking claimed the item first")
    matches(claim_booked, {"kind": "purchase.document_booked", "subject_id": item_id(4)})
    matches(
      claim_storno,
      {"kind": "ledger.storno", "subject_type": "inbox_item", "subject_id": item_id(4), "evidence": {"link_basis": "system_derived"}},
    )
