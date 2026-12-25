"""Port of tests/pg/supplier-invoice-attest-levels.pg.test.ts: attest levels (#135, migration 20261030140000), a limit
per person and two attesters from an amount, applied under the invoice's lock when an approval is recorded
(attest_supplier_invoice).

  1. Accounted's SQL rules (supplier_invoice_attest_ruling, a pg_temp twin: accounted_attest_ruling.sql) and the Python
     rules agree, case by case;
  2. one step: an attester whose limit covers the invoice attests it alone, one whose limit does not is refused and
     nothing is written;
  3. two steps: two different attesters in any order, at least one with a covering limit; the same person twice and two
     without a covering limit are refused; payment holds the invoice until the second;
  4. concurrent attests take turns on the invoice: the last one sees the others and the marker is set once;
  5. every door: the dashboard, the mail's link, v1 and MCP, with the key capped by the lower of the person's limit and
     the key's ceiling; a session cannot attest as someone else;
  6. the policy and its limits are saved together, by an owner or admin only, and every limit change is in audit_log.

The doors are attest_world's: the v1 door and, while it is agent's stub, commit_pending_operation are stood in for. The
TS called two of the SQL functions as a session; they are Python services here, so those cases go through the routes a
session has, and the EXECUTE grants of Supabase's roles are gone (PLAN 4.1 step 4).
"""

import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent import service as agent
from api.common.db.postgres import create_async_engine
from api.supplier_invoices import attest_service
from api.tests.assets.test_pg_asset_depreciation_atomic import backend_pid, committed, guarded, wait_until_blocked_on_lock
from api.tests.fixtures.pg import as_user, insert_user, refused, scalar
from api.tests.fixtures.scratch import scratch_database
from api.tests.ledger.conftest import anonymous
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.purchasing.attest_world import (
  ATTESTED,
  Doors,
  World,
  add_limit,
  add_policy,
  answers,
  approve_by_v1,
  blocked,
  commit_pending_operation,
  has,
  load_twins,
  marker,
  python_ruling,
  registered_invoice,
  seed_world,
  set_policy,
  shape,
  sql_ruling,
  trail,
)
from api.tests.purchasing.si_fakes import rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio

CASES = 220
SEED = 135


class TestTheSqlRulesAndThePythonRulesAgree:
  async def test_rules_alike_on_generated_cases_policy_limits_two_steps_rounds_registrant_members_and_keys(self, session: AsyncSession) -> None:
    await load_twins(session, "accounted_attest_ruling.sql")
    w = await seed_world(session)
    departed = str(await insert_user(session))
    people = [w.owner, w.anna, w.bo, w.cilla, w.vera, departed]
    rng = random.Random(SEED)
    mismatches: list[Any] = []
    outcomes: set[str] = set()

    for case in range(CASES):
      savepoint = await session.begin_nested()
      invoice_id = await self._generate(session, w, people, rng)
      invoice = await attest_service._load_invoice(session, w.company_id, invoice_id)
      assert invoice is not None
      facts = await attest_service._load_facts(session, w.company_id, invoice)
      for actor in people:
        for via_key in (False, True):
          ceiling = rng.choice([None, 30000, 70000]) if via_key else None
          theirs = shape(await sql_ruling(session, "supplier_invoice_attest_ruling", w, invoice_id, actor, via_key=via_key, ceiling=ceiling))
          ours = shape(await python_ruling(facts, actor, via_key=via_key, ceiling=ceiling))
          outcomes.add("/".join(part for part in theirs[:3] if part))
          if ours != theirs:
            mismatches.append({"case": case, "actor": people.index(actor), "via_key": via_key, "ceiling": ceiling, "sql": theirs, "python": ours})
      await savepoint.rollback()

    assert mismatches[:5] == []
    # The cases reach every outcome, so agreement is not agreement on a few.
    assert outcomes == {
      "record",
      "refused/ATTEST_ALREADY_GIVEN",
      "refused/ATTEST_LIMIT_EXCEEDED/key_limit",
      "refused/ATTEST_LIMIT_EXCEEDED/limit",
      "refused/ATTEST_NOT_ALLOWED/not_attester",
      "refused/ATTEST_NOT_ALLOWED/registrant",
      "refused/FORBIDDEN/not_member",
      "refused/FORBIDDEN/read_only",
      "unrestricted",
    }

  async def _generate(self, session: AsyncSession, w: World, people: list[str], rng: random.Random) -> str:
    """One company's policy and limits, and one invoice with its decisions. Answers the invoice."""
    await session.execute(
      text("UPDATE company_settings SET accounting_method = :m WHERE company_id = :c"),
      {"m": rng.choice(["accrual", "accrual", "accrual", "cash"]), "c": w.company_id},
    )
    attesters = [person for person in people if rng.random() < 0.55]
    enabled = bool(attesters) and rng.random() < 0.9
    two_step = rng.choice([0, 20000, 50000, 80000]) if enabled and len(attesters) >= 2 and rng.random() < 0.6 else None
    await session.execute(
      text("""
        INSERT INTO company_attest_policies (company_id, enabled, threshold_amount, mode, attesters, preparer_may_attest, two_step_from_sek, updated_by)
        VALUES (:c, :enabled, :threshold, :mode, CAST(:attesters AS uuid[]), :preparer, :two_step, :owner)
      """),
      {
        "c": w.company_id,
        "enabled": enabled,
        "threshold": rng.choice([None, None, 1000, 50000]),
        "mode": rng.choice(["any", "any", "all"]),
        "attesters": attesters,
        "preparer": rng.random() < 0.3,
        "two_step": two_step,
        "owner": w.owner,
      },
    )
    for person in people:
      if rng.random() >= 0.5:
        await add_limit(session, w, person, rng.choice([None, 1, 10000, 50000, 60000, 80000, 100000]))
    # A reserved scope never counts.
    if rng.random() < 0.2:
      await add_limit(session, w, w.bo, 5, "booking_review")

    foreign = rng.choice(["SEK", "SEK", "SEK", "EUR"]) == "EUR"
    total = Decimal(rng.choice(["500", "10000", "50000", "60000", "79999.99", "80000", "80000.01", "120000", "1.005", "33.33"]))
    invoice_id = await registered_invoice(
      session,
      w,
      total,
      registrant=rng.choice([w.owner, w.anna, w.bo, w.cilla]),
      currency="EUR" if foreign else "SEK",
      total_sek=total * 11 if foreign and rng.random() < 0.3 else None,
      exchange_rate=rng.choice([None, Decimal("11.5"), Decimal("10.25")]) if foreign else None,
    )
    for k in range(rng.randrange(4), 0, -1):
      await session.execute(
        text("""
          INSERT INTO supplier_invoice_attestations (company_id, supplier_invoice_id, user_id, decision, source, decided_at)
          VALUES (:c, :id, :u, :decision, 'app', :at)
        """),
        {
          "c": w.company_id,
          "id": invoice_id,
          "u": rng.choice(people),
          "decision": "approved" if rng.random() < 0.8 else "rejected",
          "at": datetime(2026, 10, 1, 9, 10 - k, tzinfo=UTC),
        },
      )
    return invoice_id


class TestOneStepAnAttesterWhoseLimitCoversTheInvoice:
  async def test_attests_alone_one_whose_limit_does_not_cover_it_is_refused_and_nothing_is_written(self, doors: Doors, session: AsyncSession) -> None:
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=50000)
    small = await registered_invoice(session, w, 30000)
    large = await registered_invoice(session, w, 80000)

    assert answers(await doors.approve(w.anna, small), 200, ATTESTED)
    assert await marker(session, small) == ("approved", True, w.anna)
    assert await trail(session, small) == [(w.anna, "approved", "app", 1, "50000.00", "30000.00")]

    assert answers(await doors.approve(w.anna, large), 403, {"error": {"code": "ATTEST_LIMIT_EXCEEDED"}})
    assert await marker(session, large) == ("registered", False, None)
    assert await trail(session, large) == []
    assert await blocked(session, w, large)

    # The CEO, without a limit, attests it.
    assert answers(await doors.approve(w.bo, large), 200, {})
    assert await marker(session, large) == ("approved", True, w.bo)
    assert not await blocked(session, w, large)

  async def test_a_viewer_attests_only_where_the_policy_names_them_and_changes_nothing_else(self, doors: Doors, session: AsyncSession) -> None:
    """crm#1569."""
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=50000)
    invoice_id = await registered_invoice(session, w, 1000)
    # The external bookkeeper who only reads, not named: no attester.
    assert answers(await doors.approve(w.vera, invoice_id), 403, {"error": {"code": "ATTEST_NOT_ALLOWED", "details": {"reason": "not_attester"}}})
    assert await trail(session, invoice_id) == []

    # The byrå's client, named: attests in the app as herself, and the policy is met.
    await set_policy(session, w, "attesters", [w.anna, w.vera])
    assert answers(await doors.approve(w.vera, invoice_id), 200, ATTESTED)
    assert await marker(session, invoice_id) == ("approved", True, w.vera)
    assert await trail(session, invoice_id) == [(w.vera, "approved", "app", 1, None, "1000.00")]
    assert not await blocked(session, w, invoice_id)

    # And through the mail's link, the same rules.
    by_link = await registered_invoice(session, w, 2000)
    assert answers(await doors.approve_by_link(w, w.vera, by_link), 200, {})
    assert await marker(session, by_link) == ("approved", True, w.vera)

    # No policy governs the invoice: attest is the one click of someone who keeps the books.
    await set_policy(session, w, "enabled", False)
    unrestricted = await registered_invoice(session, w, 1000)
    assert answers(await doors.approve(w.vera, unrestricted), 403, {"error": {"code": "FORBIDDEN", "details": {"reason": "read_only"}}})
    assert await marker(session, unrestricted) == ("registered", False, None)
    assert await trail(session, unrestricted) == []
    assert answers(await doors.approve(w.anna, unrestricted), 200, {})

    # Read access stays read access: the invoice itself is still not hers to change. RLS left her update no row; the
    # writer-role trigger refuses it here.
    async with as_user(session, UUID(w.vera), w.company_id), refused(session) as refusal:
      await session.execute(text("UPDATE supplier_invoices SET supplier_invoice_number = 'ÄNDRAD' WHERE id = :id"), {"id": invoice_id})
    assert refusal.sqlstate == "42501"

  async def test_a_viewer_rejects_in_the_app_only_where_the_policy_names_them(self, doors: Doors, session: AsyncSession) -> None:
    """crm#1569."""
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=50000)
    invoice_id = await registered_invoice(session, w, 1000)

    # Not named: refused, and nothing is written.
    assert answers(await doors.reject(w.vera, invoice_id), 403, {"error": {"code": "ATTEST_NOT_ALLOWED", "details": {"reason": "not_attester"}}})
    assert await trail(session, invoice_id) == []

    # Named: her Neka is on the trail, from the app, and the invoice stays unattested.
    await set_policy(session, w, "attesters", [w.anna, w.vera])
    assert answers(await doors.reject(w.vera, invoice_id), 200, {})
    assert [row[:3] for row in await trail(session, invoice_id)] == [(w.vera, "rejected", "app")]
    assert not (await marker(session, invoice_id))[1]

    # No policy governs the invoice: Neka is for someone who keeps the books.
    await set_policy(session, w, "enabled", False)
    unrestricted = await registered_invoice(session, w, 1000)
    assert answers(await doors.reject(w.vera, unrestricted), 403, {"error": {"code": "FORBIDDEN", "details": {"reason": "read_only"}}})
    assert await trail(session, unrestricted) == []


class TestTwoStepsTwoDifferentAttestersFromTheAmount:
  async def test_controller_first_ceo_second_through_the_mail_the_same_person_twice_and_two_without_a_covering_limit_are_refused(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=50000, two_step=50000, attesters=[w.anna, w.bo, w.owner])
    # The owner attests up to 60 000 kr as well.
    await add_limit(session, w, w.owner, 60000)
    invoice_id = await registered_invoice(session, w, 80000)

    waits = {"approved": False, "steps": 2, "approvals_needed": 1, "needs_covering": True, "remaining": [w.bo]}
    assert answers(await doors.approve(w.anna, invoice_id), 200, {"data": {"status": "registered", "attest": waits}})
    assert await marker(session, invoice_id) == ("registered", False, None)
    assert await blocked(session, w, invoice_id)

    assert answers(await doors.approve(w.anna, invoice_id), 409, {"error": {"code": "ATTEST_ALREADY_GIVEN"}})
    # The owner's 60 000 kr does not cover 80 000 kr either: two without a covering limit do not make it.
    assert answers(await doors.approve(w.owner, invoice_id), 403, {"error": {"code": "ATTEST_LIMIT_EXCEEDED"}})

    assert answers(await doors.approve_by_link(w, w.bo, invoice_id), 200, {"data": {"decision": "approved", "attested": True}})
    assert await marker(session, invoice_id) == ("approved", True, w.bo)
    assert not await blocked(session, w, invoice_id)
    assert await trail(session, invoice_id) == [
      (w.anna, "approved", "app", 1, "50000.00", "80000.00"),
      (w.bo, "approved", "email_link", 2, None, "80000.00"),
    ]

  async def test_no_fixed_order_the_ceo_first_then_the_controller_completes_it_below_the_amount_one_is_enough(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=50000, two_step=50000)
    invoice_id = await registered_invoice(session, w, 80000)
    assert answers(await doors.approve(w.bo, invoice_id), 200, {})
    assert not (await marker(session, invoice_id))[1]
    assert answers(await doors.approve(w.anna, invoice_id), 200, {})
    assert await marker(session, invoice_id) == ("approved", True, w.anna)

    below = await registered_invoice(session, w, Decimal("49999.99"))
    assert answers(await doors.approve(w.anna, below), 200, {})
    assert await marker(session, below) == ("approved", True, w.anna)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "supplier_invoice_attest_levels") as url:
    yield url


@pytest_asyncio.fixture
async def engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  eng = create_async_engine(dsn=scratch_url, application_name="test_supplier_invoice_attest_levels", pool_size=4, pool_recycle=-1)
  try:
    yield eng
  finally:
    await eng.dispose()


class TestConcurrentAttestsTakeTurnsOnTheInvoice:
  async def _two_at_once(self, engine: AsyncEngine, mode: str) -> tuple[World, str, dict[str, Any], dict[str, Any]]:
    """Anna attests and holds her transaction open; Bo attests in another, waits for the invoice, and answers once hers
    commits."""

    async def seed(s: AsyncSession) -> tuple[World, str]:
      w = await seed_world(s)
      await add_policy(s, w, mode=mode)
      return w, await registered_invoice(s, w, 10000)

    w, invoice_id = await committed(engine, seed)
    async with AsyncSession(engine) as a, AsyncSession(engine) as b:
      for tx in (a, b):
        await guarded(tx)
      first = await attest_service.attest_supplier_invoice(a, w.company_id, invoice_id, w.anna, "api")
      pid = await backend_pid(b)
      pending = asyncio.create_task(attest_service.attest_supplier_invoice(b, w.company_id, invoice_id, w.bo, "api"))
      try:
        await wait_until_blocked_on_lock(engine, pid)
        await a.commit()
        second = await pending
      finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
      await b.commit()
    return w, invoice_id, first, second

  async def test_all_two_attesters_at_once_the_second_waits_and_completes_the_policy_and_the_marker_is_set_once(self, engine: AsyncEngine) -> None:
    w, invoice_id, first, second = await self._two_at_once(engine, "all")
    assert has(first, {"ok": True, "approved": False})
    # Without the lock both would have read a round without the other, and nobody would have set the marker.
    assert has(second, {"ok": True, "approved": True})
    async with AsyncSession(engine) as s:
      assert await marker(s, invoice_id) == ("approved", True, w.bo)
      assert [(row[0], row[3]) for row in await trail(s, invoice_id)] == [(w.anna, 1), (w.bo, 2)]

  async def test_any_two_attesters_at_once_one_attests_and_the_other_finds_it_attested_with_one_row_in_the_trail(self, engine: AsyncEngine) -> None:
    w, invoice_id, first, second = await self._two_at_once(engine, "any")
    assert has(first, {"ok": True, "approved": True})
    assert second == {"ok": False, "code": "SI_APPROVE_NOT_REGISTERED", "current_status": "approved"}
    async with AsyncSession(engine) as s:
      assert (await marker(s, invoice_id))[2] == w.anna
      assert [row[0] for row in await trail(s, invoice_id)] == [w.anna]


class TestEveryDoorAndTheKeyCappedByTheLowerOfTheLimitAndItsCeiling:
  async def test_v1_a_key_attests_nothing_above_the_lower_of_the_persons_limit_and_its_ceiling_within_both_it_attests(
    self, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    # Anna attests up to 20 000 kr; from 25 000 kr two attesters, so in the app she may give the first of two.
    await add_policy(session, w, anna_limit=20000, two_step=25000)
    low_key, high_key = 10000, 50000

    # The key's ceiling is the lower: refused before the rules, as every v1 door that attests (#125).
    over_ceiling = await registered_invoice(session, w, 15000)
    by_low_key = await approve_by_v1(session, w, w.anna, low_key, over_ceiling)
    assert (by_low_key.ok, by_low_key.code, by_low_key.details) == (False, "UNATTENDED_COMMIT_LIMIT_EXCEEDED", {"attempted": 15000, "limit": 10000})
    assert await trail(session, over_ceiling) == []
    # In the app the same person attests it: 15 000 kr is within her own limit.
    assert answers(await doors.approve(w.anna, over_ceiling), 200, {})

    # The person's limit is the lower: through the key she gives no step above it, not even the first of two.
    over_limit = await registered_invoice(session, w, 30000)
    by_high_key = await approve_by_v1(session, w, w.anna, high_key, over_limit)
    assert (by_high_key.ok, by_high_key.code) == (False, "ATTEST_LIMIT_EXCEEDED")
    assert by_high_key.details == {"reason": "key_limit", "limit_sek": 20000, "amount_sek": 30000}
    assert await trail(session, over_limit) == []
    assert answers(await doors.approve(w.anna, over_limit), 200, {"data": {"attest": {"approved": False, "steps": 2}}})

    within = await registered_invoice(session, w, 8000)
    assert (await approve_by_v1(session, w, w.anna, low_key, within)).ok
    assert await trail(session, within) == [(w.anna, "approved", "api", 1, "10000.00", "8000.00")]

  async def test_mcp_the_agents_attest_over_the_persons_limit_waits_for_a_person_who_attests_it(
    self, doors: Doors, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fake_if_stubbed(monkeypatch, agent, "commit_pending_operation", commit_pending_operation)
    w = await seed_world(session)
    await add_policy(session, w, anna_limit=20000)
    invoice_id = await registered_invoice(session, w, 30000)
    # What gnubok_approve_supplier_invoice stages (mcp.api.04).
    operation_id = await scalar(
      session,
      """
      INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data)
      VALUES (:u, :c, 'approve_supplier_invoice', 'Godkänn leverantörsfaktura', CAST(:params AS jsonb), CAST(:preview AS jsonb)) RETURNING id
      """,
      u=w.anna,
      c=w.company_id,
      params=json.dumps({"supplier_invoice_id": invoice_id}),
      preview=json.dumps({"total": 30000, "currency": "SEK", "total_sek": 30000}),
    )

    async def pending_operation() -> dict[str, Any]:
      return (await rows(session, "SELECT * FROM pending_operations WHERE id = :id", id=operation_id))[0]

    # The key has no ceiling of its own: the person's limit is the lower one.
    key = {"type": "api_key", "label": "Claude", "unattendedCommitLimit": None}
    by_agent = await agent.commit_pending_operation(session, w.anna, w.company_id, await pending_operation(), commit_method="api_key", actor=key)
    assert has(by_agent, {"status": "failed", "code": "UNATTENDED_COMMIT_LIMIT_EXCEEDED", "unattended_limit": {"attempted": 30000, "limit": 20000}})
    assert (await pending_operation())["status"] == "pending"
    assert await trail(session, invoice_id) == []

    # The CEO approves it in /pending: his attest, without a limit.
    ceo = {"type": "user", "label": "ceo@example.se"}
    by_ceo = await agent.commit_pending_operation(session, w.bo, w.company_id, await pending_operation(), commit_method="user_accept", actor=ceo)
    assert by_ceo["status"] == "committed", by_ceo
    assert await marker(session, invoice_id) == ("approved", True, w.bo)
    assert await trail(session, invoice_id) == [(w.bo, "approved", "mcp", 1, None, "30000.00")]

  async def test_a_session_attests_only_as_itself_and_only_from_the_app_anonymous_cannot_attest_at_all(
    self, app: FastAPI, doors: Doors, session: AsyncSession
  ) -> None:
    w = await seed_world(session)
    await add_policy(session, w)
    invoice_id = await registered_invoice(session, w, 1000)
    # Cilla names Anna: the door reads nobody but the session's user, who is no attester.
    as_anna = {"user_id": w.anna, "p_user_id": w.anna}
    assert answers(await doors.approve(w.cilla, invoice_id, json=as_anna), 403, {"error": {"code": "ATTEST_NOT_ALLOWED"}})
    assert (await anonymous(app, "POST", f"/supplier-invoices/{invoice_id}/approve", json=as_anna)).status_code == 401
    assert await trail(session, invoice_id) == []

    # Anna's own call records 'app', whatever source or key she names.
    named = {"source": "email_link", "via_key": True, "key_ceiling": 1}
    assert answers(await doors.approve(w.anna, invoice_id, json=named, params=named), 200, ATTESTED)
    assert [row[:3] for row in await trail(session, invoice_id)] == [(w.anna, "approved", "app")]


class TestThePolicyAndItsLimitsAreSavedTogether:
  async def test_an_owner_saves_both_each_limit_is_logged_as_the_owner_and_a_member_cannot(self, doors: Doors, session: AsyncSession) -> None:
    """Inställningar > Attest."""
    w = await seed_world(session)

    async def save(user_id: str, **body: Any) -> httpx.Response:
      policy = {"enabled": True, "threshold_amount": None, "mode": "any", "preparer_may_attest": False, "two_step_from_sek": None, **body}
      return await doors.request(user_id, "PUT", "/supplier-invoices/attest-policy", json=policy)

    async def logged(action: str) -> list[tuple[str, str]]:
      found = await rows(
        session,
        """SELECT user_id::text, coalesce(new_state, old_state) ->> 'user_id' AS record FROM audit_log
            WHERE company_id = :c AND table_name = 'company_attest_limits' AND action = :a""",
        c=w.company_id,
        a=action,
      )
      return sorted((row["user_id"], row["record"]) for row in found)

    async def limits_kept() -> int:
      return await scalar(session, "SELECT count(*) FROM company_attest_limits WHERE company_id = :c", c=w.company_id)

    limits = [{"user_id": w.anna, "max_amount_sek": 50000}, {"user_id": w.bo, "max_amount_sek": None}]
    saved = {"policy": {"enabled": True, "two_step_from_sek": 50000}, "limits": {w.anna: 50000, w.bo: None}}
    assert answers(await save(w.owner, attesters=[w.anna, w.bo], two_step_from_sek=50000, limits=limits), 200, {"data": saved})
    assert await logged("INSERT") == sorted([(w.owner, w.anna), (w.owner, w.bo)])

    # A member's own call is refused, and nothing changes.
    assert (await save(w.cilla, enabled=False, attesters=[], limits=[])).status_code == 403
    assert await limits_kept() == 2

    # Dropping Anna drops her limit, logged as the admin who did it.
    assert answers(await save(w.owner, attesters=[w.bo], limits=[{"user_id": w.bo, "max_amount_sek": None}]), 200, {})
    assert await logged("DELETE") == [(w.owner, w.anna)]

    # A save that leaves the limits as they are still drops a former attester's.
    assert answers(await save(w.owner, attesters=[w.anna]), 200, {})
    assert await limits_kept() == 0

  async def test_refuses_two_steps_with_one_attester_a_limit_of_zero_and_an_unknown_scope(self, session: AsyncSession) -> None:
    w = await seed_world(session)

    async def refusal_of(write: Callable[[], Awaitable[None]]) -> tuple[str | None, str | None]:
      async with refused(session) as refusal:
        await write()
      return refusal.sqlstate, refusal.constraint

    assert await refusal_of(lambda: add_policy(session, w, two_step=1000, attesters=[w.anna])) == ("23514", "company_attest_policies_two_step_needs_two")
    assert await refusal_of(lambda: add_limit(session, w, w.anna, 0)) == ("23514", "company_attest_limits_max_amount_check")
    assert await refusal_of(lambda: add_limit(session, w, w.anna, None, "payments")) == ("23514", "company_attest_limits_scope_check")
