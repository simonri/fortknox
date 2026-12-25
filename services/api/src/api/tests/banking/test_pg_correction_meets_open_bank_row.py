"""Port of tests/pg/correction-meets-open-bank-row.pg.test.ts (9 with its parameters): a storno rättelse or a move to
another date posts a new, corrected verifikat; when that verifikat books a bank row the bank feed brought in already (its
amount corrected to the row's, its date moved onto the row's), it links that row, through every door that posts one, on real
Postgres:

- the storno rättelse from the voucher page (POST /bookkeeping/journal-entries/{id}/correct), from v1 on an API key, and as
  an approved agent proposal (correct_entry);
- "Flytta till annat datum" from the voucher page (POST /bookkeeping/journal-entries/{id}/recordate), and from v1 or an
  approved agent proposal (journal-entries.redate).

The corrected verifikat of one somebody once unlinked from a bank row (koppla bort) is left to a person, however far down
the rättelse chain. A locked year's verifikat corrected in the first open period meets nothing: its original keeps its own
row. Nor does a later rättelse of that rättelse.

The rule is the bank matcher's own (api.reconciliation.voucher_bank_link), which runs for real here: the same amount on the
same date links, nothing rivalling it. needs_stub: the v1 route is public_api's, the approval and the operation agent's."""

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.agent.service import JOURNAL_ENTRIES_REDATE, commit_pending_operation
from api.api_keys.service import generate_api_key
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.engine import create_journal_entry
from api.bookkeeping.fiscal_year_service import OperationContext
from api.models.user import User
from api.reconciliation.bank_reconciliation import unlink_reconciliation
from api.reconciliation.voucher_bank_link import link_open_bank_rows_to_voucher
from api.settings import settings
from api.tests.banking.pg_world import rows
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.bookkeeping.journal_fixtures import ledger
from api.tests.fixtures.pg import Seeded, insert_cash_account, insert_fiscal_period, insert_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/journal-entries"
BANK_DATE = "2026-03-10"
A_PERSON = CommitActor(type="user")
NOT_LINKED = {"journal_entry_id": None, "reconciliation_method": None}
log = structlog.get_logger()


def purchase(bank: int, cost: str = "5410") -> list[dict[str, Any]]:
  """A purchase of `bank` kr paid from 1930."""
  return [
    {"account_number": account, "debit_amount": debit, "credit_amount": credit}
    for account, debit, credit in ((cost, bank * 4 // 5, 0), ("2640", bank // 5, 0), ("1930", 0, bank))
  ]


@dataclass
class Books:
  client: httpx.AsyncClient
  session: AsyncSession
  s: Seeded
  cash: UUID

  async def typed(self, entry_date: str, bank: int, cost: str = "5410", fiscal_period_id: UUID | None = None) -> str:
    """A purchase paid from 1930, typed before any door met a row: posted through the engine alone."""
    entry = await create_journal_entry(
      self.session,
      self.s.company_id,
      self.s.user_id,
      {
        "fiscal_period_id": str(fiscal_period_id or self.s.fiscal_period_id),
        "entry_date": entry_date,
        "description": "Kortköp",
        "source_type": "manual",
        "lines": purchase(bank, cost),
      },
    )
    return str(entry["id"])

  async def open_row(self, amount: int, on: str = BANK_DATE) -> UUID:
    """A row the bank feed brought in, still under Att bokföra."""
    return await insert_transaction(
      self.session,
      self.s.company_id,
      self.s.user_id,
      cash_account_id=self.cash,
      amount=amount,
      transaction_date=date.fromisoformat(on),
      description="Kortköp",
    )

  async def row_state(self, tx: UUID) -> dict[str, Any]:
    [state] = await rows(self.session, "SELECT journal_entry_id::text, reconciliation_method FROM transactions WHERE id = :id", id=tx)
    return state

  async def correction_of(self, original: str) -> str:
    """The verifikat that corrects `original` (its storno rättelse or its move)."""
    found = await rows(self.session, "SELECT id::text FROM journal_entries WHERE correction_of_id = CAST(:id AS uuid) AND status = 'posted'", id=original)
    assert len(found) == 1, "one corrected verifikat"
    return found[0]["id"]

  async def meet(self, entry: str, entry_date: str = BANK_DATE) -> None:
    """The meeting a typed verifikat gets: it takes its open row."""
    voucher = {"journal_entry_id": entry, "entry_date": entry_date, "lines": [{"account_number": "1930"}]}
    linked = await link_open_bank_rows_to_voucher(self.session, self.s.company_id, self.s.user_id, voucher, log)
    assert linked["linked"] == 1

  async def unlink(self, tx: UUID) -> None:
    """Koppla bort."""
    unlinked = await unlink_reconciliation(self.session, self.s.company_id, str(tx), self.s.user_id)
    assert unlinked["success"], unlinked

  async def post(self, entry: str, action: str, body: dict[str, Any]) -> None:
    response = await self.client.post(f"{URL}/{entry}/{action}", json=body)
    assert response.status_code == 200, response.text

  async def linked_in_locked_2025(self) -> tuple[UUID, str]:
    """A 2025 verifikat linked to its own row, the year then locked."""
    year_2025 = await insert_fiscal_period(
      self.session, self.s.user_id, self.s.company_id, name="2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31)
    )
    own_row = await self.open_row(-500, "2025-12-20")
    original = await self.typed("2025-12-20", 500, "5410", year_2025)
    await self.meet(original, "2025-12-20")
    await self.session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = '2025-12-31' WHERE company_id = :c"), {"c": self.s.company_id})
    return own_row, original


async def correct_on_the_voucher_page(b: Books, entry: str, bank: int, cost: str = "5410") -> None:
  await b.post(entry, "correct", {"lines": purchase(bank, cost)})


async def correct_by_v1(b: Books, entry: str, bank: int, cost: str = "5410") -> None:
  key, key_hash, prefix = generate_api_key("live")
  await b.session.execute(
    text("""
      INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes)
      VALUES (:u, :c, :hash, :prefix, 'Bokföringsnyckel', ARRAY['bookkeeping:read', 'bookkeeping:write'])
    """),
    {"u": b.s.user_id, "c": b.s.company_id, "hash": key_hash, "prefix": prefix},
  )
  response = await b.client.post(
    f"/api/v1/companies/{b.s.company_id}/journal-entries/{entry}/correct",
    json={"lines": purchase(bank, cost)},
    headers={"Authorization": f"Bearer {key}", "Idempotency-Key": f"pg-correction-bank-{uuid4()}"},
  )
  assert response.status_code == 200, response.text


async def correct_by_proposal(b: Books, entry: str, bank: int, cost: str = "5410") -> None:
  [operation] = await rows(
    b.session,
    """INSERT INTO pending_operations (user_id, company_id, operation_type, title, params)
       VALUES (:u, :c, 'correct_entry', 'correct_entry', CAST(:params AS jsonb)) RETURNING *""",
    u=b.s.user_id,
    c=b.s.company_id,
    params=json.dumps({"entry_id": entry, "lines": purchase(bank, cost)}),
  )
  result = await run_with_actor(
    A_PERSON,
    lambda: commit_pending_operation(b.session, b.s.user_id, b.s.company_id, operation, commit_method="user_accept", actor={"type": "user"}),
  )
  assert result["status"] == "committed", result


async def move_on_the_voucher_page(b: Books, entry: str, to: str) -> None:
  await b.post(entry, "recordate", {"new_entry_date": to})


async def move_by_operation(b: Books, entry: str, to: str) -> None:
  ctx = OperationContext(session=b.session, company_id=b.s.company_id, user_id=b.s.user_id, log=log)
  outcome = await run_with_actor(A_PERSON, lambda: JOURNAL_ENTRIES_REDATE.run(ctx, {"journal_entry_id": entry, "new_entry_date": to}, dry_run=False))
  assert outcome.ok, outcome


type CorrectDoor = Callable[[Books, str, int], Awaitable[None]]
type MoveDoor = Callable[[Books, str, str], Awaitable[None]]

CORRECT_DOORS = [
  pytest.param(correct_on_the_voucher_page, id="the voucher page"),
  pytest.param(
    correct_by_v1,
    id="v1 on an API key",
    marks=pytest.mark.needs_stub("route:POST /api/v1/companies/[companyId]/journal-entries/[id]/correct"),
  ),
  pytest.param(correct_by_proposal, id="an approved agent proposal", marks=pytest.mark.needs_stub("api.agent.service.commit_pending_operation")),
]
MOVE_DOORS = [
  pytest.param(move_on_the_voucher_page, id="the voucher page"),
  pytest.param(move_by_operation, id="v1 and an approved agent proposal", marks=pytest.mark.needs_stub("api.agent.service.JOURNAL_ENTRIES_REDATE")),
]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  monkeypatch.setattr(settings, "POSTING_EVENTS", "")


@pytest_asyncio.fixture
async def b(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> Books:
  s = await ledger(session, user, company, "2640", "5410", "5420", "5460")
  await session.execute(
    text("""
      INSERT INTO company_settings (user_id, company_id, entity_type, accounting_method, vat_registered)
      VALUES (:u, :c, 'aktiebolag', 'accrual', true)
    """),
    {"u": user.id, "c": company},
  )
  return Books(client, session, s, await insert_cash_account(session, company, "1930", is_primary=True))


class TestAStornoRattelseWhoseCorrectedVerifikatBooksAnOpenRowLinksIt:
  @pytest.mark.parametrize("correct", CORRECT_DOORS)
  async def test_the_door(self, b: Books, correct: CorrectDoor) -> None:
    row = await b.open_row(-500)
    # Typed for the wrong amount: nothing for the row.
    entry = await b.typed(BANK_DATE, 480)
    assert await b.row_state(row) == NOT_LINKED

    await correct(b, entry, 500)

    assert await b.row_state(row) == {"journal_entry_id": await b.correction_of(entry), "reconciliation_method": "auto_exact"}


class TestAMoveToAnotherDateWhoseVerifikatThenBooksAnOpenRowLinksIt:
  @pytest.mark.parametrize("move", MOVE_DOORS)
  async def test_the_door(self, b: Books, move: MoveDoor) -> None:
    row = await b.open_row(-500)
    # Typed nine days off: beyond the matcher's reach.
    entry = await b.typed("2026-03-01", 500)
    assert await b.row_state(row) == NOT_LINKED

    await move(b, entry, BANK_DATE)

    assert await b.row_state(row) == {"journal_entry_id": await b.correction_of(entry), "reconciliation_method": "auto_exact"}


class TestTheCorrectedVerifikatOfOneSomebodyOnceUnlinkedFromABankRowIsLeftToAPerson:
  async def test_a_storno_rattelse_of_the_cost_account_only(self, b: Books) -> None:
    row = await b.open_row(-500)
    entry = await b.typed(BANK_DATE, 500)
    await b.meet(entry)
    await b.unlink(row)

    await correct_on_the_voucher_page(b, entry, 500, "5420")

    await b.correction_of(entry)
    assert await b.row_state(row) == NOT_LINKED


class TestARattelseChainAndAMovedRattelse:
  async def test_leaves_a_rattelse_of_a_rattelse_of_a_verifikat_somebody_unlinked_to_a_person(self, b: Books) -> None:
    row = await b.open_row(-500)
    first = await b.typed(BANK_DATE, 500)
    await b.meet(first)
    await b.unlink(row)

    # Corrected twice, the bank line the same each time.
    await correct_on_the_voucher_page(b, first, 500, "5420")
    second = await b.correction_of(first)
    await correct_on_the_voucher_page(b, second, 500, "5460")
    await b.correction_of(second)

    assert await b.row_state(row) == NOT_LINKED

  async def test_a_locked_years_verifikat_corrected_in_the_first_open_period_links_no_row_of_the_open_year(self, b: Books) -> None:
    own_row, original = await b.linked_in_locked_2025()
    # An unrelated row of the open year with the same amount on the date the rättelse is given.
    unrelated = await b.open_row(-500)

    await b.post(original, "correct", {"lines": purchase(500, "5420"), "entry_date": BANK_DATE})

    # The original still stands with its own row; the rättelse took no row of the open year.
    await b.correction_of(original)
    assert await b.row_state(own_row) == {"journal_entry_id": original, "reconciliation_method": "auto_exact"}
    assert await b.row_state(unrelated) == NOT_LINKED

  async def test_a_later_rattelse_of_that_rattelse_links_no_row_of_the_open_year_either(self, b: Books) -> None:
    own_row, original = await b.linked_in_locked_2025()
    await b.post(original, "correct", {"lines": purchase(500, "5420"), "entry_date": BANK_DATE})
    moved = await b.correction_of(original)
    # An unrelated row of the open year with the amount the next rättelse gives. The candidate read keeps that rättelse:
    # it drops one only while its direct original is posted, and the moved rättelse is reversed by then.
    unrelated = await b.open_row(-600)

    # The moved rättelse corrected again in the open year: it is reversed, the original still stands.
    await correct_on_the_voucher_page(b, moved, 600, "5460")
    await b.correction_of(moved)

    assert await b.row_state(own_row) == {"journal_entry_id": original, "reconciliation_method": "auto_exact"}
    assert await b.row_state(unrelated) == NOT_LINKED
