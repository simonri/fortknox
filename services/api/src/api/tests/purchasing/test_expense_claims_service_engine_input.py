"""Port of src/lib/expenses/__tests__/expense-claims-service.engine-input.test.ts (4 cases).

Posting port, step 2: what the expense claim producer hands the engine, recorded call by call and compared with Accounted's
committed fixture (fixtures/expense_claims_service.engine-input.json, copied verbatim), taken before the producer went
through the port: registration's createJournalEntry and the claim removal's reverseEntry, every argument in order, trailing
absent ones dropped. With POSTING_EVENTS=shadow the engine must get the same arguments plus only the event link, and a
refused event write must still post.

The company, its employee, underlag, inbox item and claims are real rows and only the engine is replaced: it answers a
posted verifikat of the company (the claim's foreign key). The ids the database draws are recorded as the fixture's. Each
scenario runs in a savepoint of its own.
"""

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import engine
from api.expenses.claims_service import Failure, delete_expense_claim, register_expense_claim
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_document, insert_inbox_item
from api.tests.bookkeeping.conftest import refuse_writes
from api.tests.bookkeeping.test_invoice_payment_entries_engine_input import as_recorded, events_of, matches
from api.tests.fixtures.engine_input import RECORDED_UNDEFINED, event_inserts, left_out, record_engine_call, seed_recorded_company
from api.tests.purchasing.test_expense_claim_routes import insert_claim
from api.tests.purchasing.test_mileage_routes import insert_employee
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

FIXTURE = Path(__file__).parent / "fixtures" / "expense_claims_service.engine-input.json"
COMPANY = "00000000-0000-4000-8000-00000000c001"
USER = "00000000-0000-4000-8000-00000000a001"
EMPLOYEE = "00000000-0000-4000-8000-00000000e001"
DOCUMENT = "00000000-0000-4000-8000-00000000d001"
INBOX_ITEM = "00000000-0000-4000-8000-00000000b001"
PERIOD = "00000000-0000-4000-8000-00000000f001"
LINKED_ENTRY = "00000000-0000-4000-8000-0000000fe001"
SOURCED_ENTRY = "00000000-0000-4000-8000-0000000fe002"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def claim_id(index: int) -> str:
  """The claim's id in the fixture, one per scenario."""
  return f"00000000-0000-4000-8000-{index + 1:012d}"


def register_input(description: str, day: int, amount: float, vat_amount: float, expense_account: str, **extra: Any) -> dict[str, Any]:
  return {
    "description": description,
    "expense_date": f"2026-09-{day:02d}",
    "amount": amount,
    "vat_amount": vat_amount,
    "currency": "SEK",
    "expense_account": expense_account,
    **extra,
  }


OWNER_CLAIM = "owner claim in SEK with ingående moms (aktiebolag)"
EMPLOYEE_CLAIM = "employee claim with a project tag, underlag and inbox item"
FOREIGN_CLAIM = "foreign currency claim at an explicit rate"
REVERSE_CHARGE_CLAIM = "service bought abroad under reverse charge"
CUSTOM_LINES_CLAIM = "custom lines from the advanced booking step"
LINKED_REMOVAL = "registered claim with its back-link: storno of its verifikat"
SOURCED_REMOVAL = "registered claim whose back-link write failed: storno of the verifikat naming it"

# (name, entity type, input): EMPLOYEE, DOCUMENT and INBOX_ITEM stand for the company's own rows.
REGISTER: list[tuple[str, str, dict[str, Any]]] = [
  (OWNER_CLAIM, "aktiebolag", register_input("USB-hubb", 1, 500, 100, "5410", claimant_name="Joakim Hansson")),
  (
    "owner claim of an enskild firma (egen insättning)",
    "enskild_firma",
    register_input("Pärmar", 2, 125, 25, "6110", claimant_name="Ägaren"),
  ),
  (
    EMPLOYEE_CLAIM,
    "aktiebolag",
    register_input("Tågbiljett", 3, 265, 15, "5810", employee_id=EMPLOYEE, document_id=DOCUMENT, inbox_item_id=INBOX_ITEM, dimensions={"6": "P100"}),
  ),
  (
    FOREIGN_CLAIM,
    "aktiebolag",
    register_input("Konferensavgift", 4, 100, 0, "6990", claimant_name="Joakim Hansson", currency="EUR", exchange_rate=11.25),
  ),
  (
    REVERSE_CHARGE_CLAIM,
    "aktiebolag",
    register_input("Molntjänst", 5, 800, 0, "6540", claimant_name="Joakim Hansson", reverse_charge="eu_services"),
  ),
  (
    CUSTOM_LINES_CLAIM,
    "aktiebolag",
    register_input(
      "Lunch med kund",
      6,
      560,
      0,
      "6071",
      claimant_name="Joakim Hansson",
      lines=[
        {"account_number": "6071", "debit_amount": 500, "credit_amount": 0, "line_description": "Representation"},
        {"account_number": "2641", "debit_amount": 60, "credit_amount": 0, "line_description": "Moms"},
        {"account_number": "2893", "debit_amount": 0, "credit_amount": 560},
      ],
    ),
  ),
]


class Books:
  """The fixture's company with the rows the scenarios name, and what the engine was handed."""

  def __init__(self, session: AsyncSession, user: User) -> None:
    self.session = session
    self.user = user
    self.company = UUID(COMPANY)
    self.rows: dict[str, str] = {}
    self.ids: dict[str, str] = {}
    self.creates: list[list[Any]] = []
    self.reversals: list[list[Any]] = []

  def as_fixture(self, value: Any) -> Any:
    """`value` with the ids the database drew as the fixture's."""
    if isinstance(value, dict):
      return {key: self.as_fixture(item) for key, item in value.items()}
    if isinstance(value, list):
      return [self.as_fixture(item) for item in value]
    return self.ids.get(value, value) if isinstance(value, str) else value

  def recorded(self, calls: list[list[Any]]) -> list[Any]:
    return [self.as_fixture(as_recorded(record_engine_call(left_out(call)))) for call in calls]


@pytest_asyncio.fixture
async def books(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Books:
  await seed_recorded_company(session, COMPANY, USER)
  user = await session.get_one(User, UUID(USER))
  books = Books(session, user)
  await session.execute(
    text("INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end) VALUES (:id, :u, :c, '2026', '2026-01-01', '2026-12-31')"),
    {"id": PERIOD, "u": USER, "c": COMPANY},
  )
  books.rows = {
    EMPLOYEE: str(await insert_employee(session, books.company, user, "Sofie", "Persson")),
    DOCUMENT: str(await insert_document(session, books.company, user.id)),
    INBOX_ITEM: str(await insert_inbox_item(session, books.company, user.id)),
  }
  books.ids = {actual: name for name, actual in books.rows.items()}

  async def create_journal_entry(session_: AsyncSession, *args: Any) -> dict[str, Any]:
    books.creates.append([session_, *args])
    return {**args[2], "id": str(await posted_entry(session, books.company, user))}

  async def reverse_entry(session_: AsyncSession, *args: Any) -> dict[str, Any]:
    books.reversals.append([session_, *args])
    return {"id": "je-storno"}

  monkeypatch.setattr(engine, "create_journal_entry", create_journal_entry)
  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  return books


async def taken_events(books: Books, attempts: list[str]) -> dict[str, Any]:
  ids = (await books.session.execute(text("SELECT id::text FROM business_events WHERE company_id = :c"), {"c": books.company})).scalars().all()
  return {"events": books.as_fixture(await events_of(books.session, list(ids))), "attempts": len(attempts)}


async def run_register(books: Books) -> list[dict[str, Any]]:
  out = []
  for index, (name, entity_type, input_) in enumerate(REGISTER):
    books.creates.clear()
    savepoint = await books.session.begin_nested()
    await books.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": entity_type, "c": books.company})
    own = {key: books.rows.get(value, value) if isinstance(value, str) else value for key, value in input_.items()}
    with event_inserts((await books.session.connection()).sync_connection) as attempts:
      result = await register_expense_claim(books.session, COMPANY, USER, own)
    assert not isinstance(result, Failure), (name, result)
    books.ids[str(result["id"])] = claim_id(index)
    out.append({"name": name, "calls": books.recorded(books.creates), **await taken_events(books, attempts)})
    await savepoint.rollback()
  return out


async def run_delete(books: Books) -> list[dict[str, Any]]:
  out = []
  for index, (name, entry_name) in enumerate(((LINKED_REMOVAL, LINKED_ENTRY), (SOURCED_REMOVAL, SOURCED_ENTRY))):
    books.reversals.clear()
    savepoint = await books.session.begin_nested()
    linked = entry_name == LINKED_ENTRY
    claim = UUID(claim_id(index))
    if linked:
      entry = await posted_entry(books.session, books.company, books.user)
    else:
      entry = (
        await books.session.execute(
          text("""
            INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type,
                                         source_id, status, committed_at)
            VALUES (:u, :c, :p, 'A', 1, '2026-09-01', 'Utlägg', 'expense_claim', :claim, 'posted', now()) RETURNING id
          """),
          {"u": USER, "c": COMPANY, "p": PERIOD, "claim": claim},
        )
      ).scalar_one()
    books.ids[str(entry)] = entry_name
    await insert_claim(books.session, books.company, books.user, id=claim, journal_entry_id=entry if linked else None)
    with event_inserts((await books.session.connection()).sync_connection) as attempts:
      result = await delete_expense_claim(books.session, COMPANY, USER, str(claim))
    assert result == {"ok": True, "reversal_entry_id": "je-storno"}, name
    out.append({"name": name, "calls": books.recorded(books.reversals), **await taken_events(books, attempts)})
    await savepoint.rollback()
  return out


class TestExpenseClaimsEngineInput:
  async def test_hands_the_engine_exactly_what_it_handed_it_before_the_port(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "")
    register, remove = await run_register(books), await run_delete(books)
    recorded = {
      "createJournalEntry": [{"name": r["name"], "calls": r["calls"]} for r in register],
      "reverseEntry": [{"name": r["name"], "calls": r["calls"]} for r in remove],
    }
    assert recorded == json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert [event for r in (*register, *remove) for event in r["events"]] == []

  async def test_with_posting_events_shadow_hands_the_engine_the_same_arguments_plus_only_the_event_link(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off_register, off_remove = await run_register(books), await run_delete(books)
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    register, remove = await run_register(books), await run_delete(books)

    for run, off in zip(register, off_register, strict=True):
      [before], [call] = off["calls"], run["calls"]
      [event] = run["events"]
      assert UUID_RE.match(event["id"]), run["name"]
      assert call[0] == 7, run["name"]
      assert call[1:5] == before[1:5], run["name"]
      # The adapter's commitMethod and rubricVersion positions, undefined as before.
      assert call[5:7] == [RECORDED_UNDEFINED, RECORDED_UNDEFINED], run["name"]
      assert call[7] == {"businessEvent": {"id": event["id"], "role": "produced", "onFailure": "log"}}, run["name"]
    for run, off in zip(remove, off_remove, strict=True):
      [before], [call] = off["calls"], run["calls"]
      [event] = run["events"]
      assert (before[0], call[0]) == (6, 6), run["name"]
      assert call[1:5] == before[1:5], run["name"]
      assert call[5] == RECORDED_UNDEFINED, run["name"]
      assert before[6] == {"expenseClaimRemoval": True}, run["name"]
      assert call[6] == {"expenseClaimRemoval": True, "businessEvent": {"id": event["id"], "role": "reversal", "onFailure": "log"}}, run["name"]

  async def test_with_posting_events_shadow_a_refused_event_write_still_posts_with_exactly_the_off_call(
    self, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "off")
    off = [*await run_register(books), *await run_delete(books)]
    await refuse_writes(books.session, "business_events")
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    shadow = [*await run_register(books), *await run_delete(books)]
    assert [r["calls"] for r in shadow] == [r["calls"] for r in off]
    # The write was tried once per posting, and refused.
    assert [r["attempts"] for r in off] == [0] * len(off)
    assert [r["attempts"] for r in shadow] == [1] * len(shadow)

  async def test_records_what_happened_in_business_terms(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "POSTING_EVENTS", "shadow")
    events = {r["name"]: r["events"][0] for r in [*await run_register(books), *await run_delete(books)]}

    matches(
      events[OWNER_CLAIM],
      {
        "kind": "expense.claimed",
        "category": None,
        "occurred_on": "2026-09-01",
        "subject_type": "expense_claim",
        "subject_id": claim_id(0),
        "party_type": None,
        "party_id": None,
        "currency": "SEK",
        "amount": 500,
        "amount_sek": 500,
        "tax_amounts": [{"tax": "vat", "treatment": None, "amount_sek": 100}],
        "evidence": {"link_basis": "user_created"},
        "pending_operation_id": None,
        "jurisdiction": "SE",
      },
    )
    assert re.match(r"^se\.expense-claim@", events[OWNER_CLAIM]["mapping_version"])
    matches(
      events[EMPLOYEE_CLAIM],
      {
        "party_type": "employee",
        "party_id": EMPLOYEE,
        "evidence": {"document_id": DOCUMENT, "inbox_item_id": INBOX_ITEM, "link_basis": "user_created"},
      },
    )
    matches(events[FOREIGN_CLAIM], {"currency": "EUR", "amount": 100, "amount_sek": 1125, "tax_amounts": []})
    matches(events[REVERSE_CHARGE_CLAIM], {"amount_sek": 800, "tax_amounts": []})
    # A person's own lines: no automatic kontering made them.
    matches(events[CUSTOM_LINES_CLAIM], {"mapping_version": None, "tax_amounts": [{"tax": "vat", "amount_sek": 60}]})
    matches(
      events[LINKED_REMOVAL],
      {
        "kind": "ledger.storno",
        "subject_type": "expense_claim",
        "subject_id": claim_id(0),
        "amount": None,
        "evidence": {"link_basis": "user_created"},
      },
    )
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", events[LINKED_REMOVAL]["occurred_on"])
