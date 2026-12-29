"""Port of tests/pg/opening-balance-correct-api-relink.pg.test.ts (3 cases): correcting a year's IB through the API doors,
where no user is signed in to the database (app.user_id is unset).

Before 20261018200000 the relink read the caller's role from the session, so it was refused after the old IB was already
stornoed, and the year was left with no live IB. Pinned at every door: the year is linked to the corrected IB, the old one
is stornoed once, exactly one IB is live and the series has no gap; a member's key is refused with nothing booked or staged.

The doors are the v1 route, the staged and approved gnubok_correct_opening_balances (both needs_stub), and the operation
both end in (api.sie.opening_balance.service as src/lib/operations/opening-balances.ts runs it), which carries the cases
until those land.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from api.api_keys.service import generate_api_key
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.fiscal_year_service import OperationContext
from api.bookkeeping.journal_rpc import detect_voucher_gaps
from api.mcp.service import execute_gnubok_tool
from api.sie.opening_balance.service import correct_opening_balances, set_opening_balances
from api.tests.fixtures.pg import insert_company_member, insert_fiscal_period, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCOPES = ["companies:read", "reports:read", "bookkeeping:write", "pending_operations:approve"]
IB_LINES = [("1930", 100000), ("1510", 20000), ("2081", -25000), ("2440", -15000), ("2091", -80000)]
# 1 500 kronor less in the bank and on 2440: a supplier paid before the year began.
IB_CORRECTED = [("1930", 98500), ("1510", 20000), ("2081", -25000), ("2440", -13500), ("2091", -80000)]


@dataclass(frozen=True)
class Key:
  """A person's key as Settings > API keys stores one."""

  user_id: UUID
  id: UUID
  secret: str


@dataclass(frozen=True)
class World:
  session: AsyncSession
  client: httpx.AsyncClient
  company_id: UUID
  year: UUID
  owner: Key


async def insert_key(session: AsyncSession, user_id: UUID, company_id: UUID, name: str) -> Key:
  secret, key_hash, prefix = generate_api_key("live")
  key_id = await scalar(
    session,
    """
    INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, name, scopes, sod_acknowledged_at, sod_acknowledged_by)
    VALUES (:u, :c, :hash, :prefix, :name, :scopes, now(), :u) RETURNING id
    """,
    u=user_id,
    c=company_id,
    hash=key_hash,
    prefix=prefix,
    name=name,
    scopes=SCOPES,
  )
  return Key(user_id, key_id, secret)


def signed(lines: list[tuple[str, int]]) -> list[dict[str, Any]]:
  return [{"account_number": account, "amount": amount} for account, amount in lines]


def sided(lines: list[tuple[str, int]]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": max(amount, 0), "credit_amount": max(-amount, 0)} for account, amount in lines]


# ── The doors: each corrects the year's IB on a key and answers (the refusal's code, the corrected and the old IB) ────

type Answer = tuple[str | None, dict[str, Any]]


async def by_operation(w: World, key: Key, *, setting: bool = False) -> Answer:
  assert await scalar(w.session, "SELECT app.current_user_id()") is None
  ctx = OperationContext(w.session, w.company_id, key.user_id, structlog.get_logger("test"))
  run, lines = (set_opening_balances, IB_LINES) if setting else (correct_opening_balances, IB_CORRECTED)
  input_ = {"fiscal_period_id": str(w.year), "lines": sided(lines)}
  outcome = await run_with_actor(CommitActor(type="api_key", label="Bokföringsbyrån"), lambda: run(ctx, input_, balance_sheet_only=True))
  return (None, outcome.data) if outcome.ok else (outcome.code, {})


async def by_v1(w: World, key: Key, *, setting: bool = False) -> Answer:
  response = await w.client.post(
    f"/api/v1/companies/{w.company_id}/fiscal-periods/{w.year}/opening-balances/{'manual' if setting else 'correct'}",
    json={"lines": signed(IB_LINES if setting else IB_CORRECTED)},
    headers={"Authorization": f"Bearer {key.secret}", "Idempotency-Key": f"pg-ib-relink-{uuid4()}"},
  )
  body = response.json()
  if response.status_code == 403:
    return body["error"]["code"], {}
  assert response.status_code == 201, response.text
  return None, body["data"]


async def by_mcp(w: World, key: Key) -> Answer:
  actor = {"type": "api_key", "id": str(key.id), "label": "Bokföringsbyrån", "unattendedCommitLimit": None, "allowedCompanyIds": None}

  async def tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return await execute_gnubok_tool(w.session, name, args, str(w.company_id), str(key.user_id), actor)

  booked = await entry_count(w)
  try:
    staged = await tool("gnubok_correct_opening_balances", {"fiscal_period_id": str(w.year), "lines": signed(IB_CORRECTED)})
  except Exception as refusal:
    code = getattr(refusal, "code", None)
    if code is None:
      raise
    return code, {}
  assert staged["staged"] is True
  # Staging books nothing.
  assert await entry_count(w) == booked
  approved = await tool("gnubok_approve_pending_operation", {"operation_id": staged["operation_id"], "confirmed": True})
  assert approved["status"] == "committed", approved
  assert await scalar(w.session, "SELECT status FROM pending_operations WHERE id = CAST(:id AS uuid)", id=staged["operation_id"]) == "committed"
  return None, approved["data"]


type Door = Callable[[World, Key], Awaitable[Answer]]

V1 = "route:POST /api/v1/companies/[companyId]/fiscal-periods/[id]/opening-balances/correct"
DOORS = pytest.mark.parametrize(
  "door",
  [
    pytest.param(by_operation, id="the operation"),
    pytest.param(by_v1, id="v1", marks=pytest.mark.needs_stub(V1)),
    pytest.param(by_mcp, id="mcp", marks=pytest.mark.needs_stub("api.mcp.service.execute_gnubok_tool")),
  ],
)


# ── The year's books ──────────────────────────────────────────────────────────


async def entry_count(w: World) -> int:
  return await scalar(w.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=w.company_id)


async def year_state(w: World, old_entry: str) -> dict[str, Any]:
  """The year's IB pointer, its live IB verifikat, the old IB's status, the stornos (status, what each reverses) and the gaps."""

  async def rows(sql: str, **params: Any) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in await w.session.execute(text(sql), params)]

  [(pointer, is_set)] = await rows("SELECT opening_balance_entry_id::text, opening_balances_set FROM fiscal_periods WHERE id = :p", p=w.year)
  live = await rows("SELECT id::text FROM journal_entries WHERE fiscal_period_id = :p AND source_type = 'opening_balance' AND status = 'posted'", p=w.year)
  stornos = await rows(
    "SELECT status, reverses_id::text FROM journal_entries WHERE fiscal_period_id = :p AND source_type = 'storno' ORDER BY voucher_number", p=w.year
  )
  return {
    "pointer": pointer,
    "set": is_set,
    "live_ib": [entry_id for (entry_id,) in live],
    "old_status": await scalar(w.session, "SELECT status FROM journal_entries WHERE id = CAST(:id AS uuid)", id=old_entry),
    "stornos": stornos,
    "gaps": await detect_voucher_gaps(w.session, w.company_id, w.year, "A"),
  }


@pytest_asyncio.fixture
async def world(session: AsyncSession, client: httpx.AsyncClient, request: pytest.FixtureRequest) -> World:
  s = await seed_company(session)
  year = s.fiscal_period_id
  if request.param == 2027:
    year = await insert_fiscal_period(session, s.user_id, s.company_id, name="2027", period_start=date(2027, 1, 1), period_end=date(2027, 12, 31))
  return World(session, client, s.company_id, year, await insert_key(session, s.user_id, s.company_id, "Bokföringsbyrån"))


async def set_ib(w: World, door: Door) -> str:
  """The year's IB as a company new to Fortknox types it, through the v1 route when that is the door under test."""
  code, data = await (by_v1 if door is by_v1 else by_operation)(w, w.owner, setting=True)
  assert code is None, code
  return data["journal_entry_id"]


@DOORS
class TestCorrectingAnIbThroughTheApiDoorsRelinksTheYear:
  @pytest.mark.parametrize("world", [2026, 2027], indirect=True)
  async def test_the_corrected_ib_is_booked_and_linked_the_old_one_stornoed_no_gap(self, world: World, door: Door) -> None:
    old_entry = await set_ib(world, door)
    code, data = await door(world, world.owner)
    assert code is None, code
    assert (data["reversed_entry_id"], data["total_debit"]) == (old_entry, 118500)
    new_entry = data["journal_entry_id"]
    assert await year_state(world, old_entry) == {
      "pointer": new_entry,
      "set": True,
      "live_ib": [new_entry],
      "old_status": "reversed",
      "stornos": [("posted", old_entry)],
      "gaps": [],
    }

  @pytest.mark.parametrize("world", [2026], indirect=True)
  async def test_a_member_key_is_refused_before_anything_is_booked_or_staged(self, world: World, door: Door) -> None:
    old_entry = await set_ib(world, door)
    member = await insert_user(world.session)
    await insert_company_member(world.session, world.company_id, member, "member")
    key = await insert_key(world.session, member, world.company_id, "Medarbetarens nyckel")

    assert await door(world, key) == ("FORBIDDEN", {})

    assert await entry_count(world) == 1
    assert await year_state(world, old_entry) == {
      "pointer": old_entry,
      "set": True,
      "live_ib": [old_entry],
      "old_status": "posted",
      "stornos": [],
      "gaps": [],
    }
    assert await scalar(world.session, "SELECT count(*) FROM pending_operations WHERE company_id = :c", c=world.company_id) == 0
