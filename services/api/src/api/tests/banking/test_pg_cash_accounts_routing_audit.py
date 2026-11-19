"""Port of tests/pg/cash-accounts-routing-audit.pg.test.ts (13): migration 20260921070500 (desk crm#59).

cash_accounts.enabled and .is_primary redirect an automatic account choice (resolveSettlementAccount, the skattekonto
__PRIMARY_SEK__ counter account), so a change is a behandlingsregel change (BFNAR 2013:2 p. 9.16): the kept SQL
trigger audit_cash_accounts_routing writes who, when and from/to into the immutable audit_log.
make_cash_account_primary (api.cash_accounts.primary) checks eligibility and swaps the flag in one transaction;
set_cash_account_primary (api.cash_accounts.psd2) keeps carrying the flag for system merges with no rule.

Caller roles become session contexts (pg_world): `withUserContext` is `as_user`, `runAsServiceRole` is `as_service`
(no user: the trigger's 'system'). The caller-set actor type (`gnubok.actor_type` in Accounted) is the context's
actor_type, which the trigger reads through app.actor_type() (PLAN 4.1 step 3). The row-lock race runs on a scratch
database of this module's own, and observes the disable's lock wait (pg_blocking_pids) where the TS raced a 400 ms
timer.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.cash_accounts.primary import make_cash_account_primary, primary_ineligible_reason
from api.cash_accounts.psd2 import set_cash_account_primary
from api.common.db import DBContext, set_session_context
from api.tests.banking.pg_world import as_service, as_user, backend_pid, insert_cash_account, refusal, rows, scratch_engine_for, wait_blocked
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user, set_active_company
from api.tests.fixtures.scratch import scratch_database
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

pytestmark = pytest.mark.asyncio


async def routing_log(session: AsyncSession, record_id: str) -> list[dict[str, Any]]:
  """Rows the routing trigger wrote for one account."""
  return await rows(
    session,
    """SELECT action, user_id, actor_id, actor_type, company_id,
              (old_state->>'enabled')::boolean    AS old_enabled,
              (new_state->>'enabled')::boolean    AS new_enabled,
              (old_state->>'is_primary')::boolean AS old_primary,
              (new_state->>'is_primary')::boolean AS new_primary
         FROM public.audit_log
        WHERE table_name = 'cash_accounts' AND record_id = :id
        ORDER BY created_at, id""",
    id=record_id,
  )


async def seed(session: AsyncSession, role: str = "owner") -> tuple[UUID, UUID]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, role)
  await set_active_company(session, user_id, company_id)
  return user_id, company_id


async def primary_ids(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  return await rows(session, "SELECT id::text FROM public.cash_accounts WHERE company_id = :c AND is_primary", c=company_id)


class TestAuditCashAccountsRoutingTrigger:
  async def test_logs_a_user_turning_an_account_off_with_the_user_as_actor_and_from_to(self, session: AsyncSession) -> None:
    user_id, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930")

    await as_user(session, user_id)
    updated = await session.execute(text("UPDATE public.cash_accounts SET enabled = false WHERE id = :id"), {"id": account})
    assert updated.rowcount == 1  # type: ignore[attr-defined]
    assert await routing_log(session, account) == [
      {
        "action": "UPDATE",
        "user_id": user_id,
        "actor_id": user_id,
        "actor_type": "user",
        "company_id": company_id,
        "old_enabled": True,
        "new_enabled": False,
        "old_primary": False,
        "new_primary": False,
      }
    ]

  async def test_logs_a_service_role_change_explicitly_as_system_with_no_user(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930", enabled=False)

    # The shape of reenableIfUnused() on a service client (Stripe sync, cron).
    await as_service(session)
    await session.execute(text("UPDATE public.cash_accounts SET enabled = true WHERE id = :id"), {"id": account})

    assert await routing_log(session, account) == [
      {
        "action": "UPDATE",
        "user_id": None,
        "actor_id": None,
        "actor_type": "system",
        "company_id": company_id,
        "old_enabled": False,
        "new_enabled": True,
        "old_primary": False,
        "new_primary": False,
      }
    ]

  async def test_lets_an_actor_type_the_caller_set_win_over_the_default(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930")
    await set_session_context(session, DBContext(actor_type="cron"))
    await session.execute(text("UPDATE public.cash_accounts SET enabled = false WHERE id = :id"), {"id": account})
    assert [r["actor_type"] for r in await routing_log(session, account)] == ["cron"]

  async def test_writes_nothing_when_neither_column_changes_sync_churn_and_same_value_rewrites(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930")
    await as_service(session)
    # What a bank sync does all day: balances and names, and an upsert that rewrites enabled/is_primary with the value
    # they already have.
    await session.execute(
      text("UPDATE public.cash_accounts SET balance = 1234.56, name = 'Renamed', enabled = true, is_primary = false WHERE id = :id"), {"id": account}
    )
    assert await routing_log(session, account) == []

  async def test_logs_both_rows_of_a_primary_swap(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    source = await insert_cash_account(session, company_id, "1930", is_primary=True)
    target = await insert_cash_account(session, company_id, "1940")
    await as_service(session)
    await make_cash_account_primary(session, company_id, target)
    assert [[r["old_primary"], r["new_primary"]] for r in await routing_log(session, source)] == [[True, False]]
    assert [[r["old_primary"], r["new_primary"]] for r in await routing_log(session, target)] == [[False, True]]


CASES = [
  {"label": "an enabled SEK bank account", "ledger_account": "1940", "currency": "SEK", "enabled": True, "reason": None},
  {"label": "the low end of the range", "ledger_account": "1920", "currency": "SEK", "enabled": True, "reason": None},
  {"label": "a disabled account", "ledger_account": "1940", "currency": "SEK", "enabled": False, "reason": "disabled"},
  {"label": "a currency account", "ledger_account": "1950", "currency": "EUR", "enabled": True, "reason": "not_sek"},
  {"label": "a PSP clearing account", "ledger_account": "1686", "currency": "SEK", "enabled": True, "reason": "not_bank_account"},
  {"label": "a till", "ledger_account": "1910", "currency": "SEK", "enabled": True, "reason": "not_bank_account"},
  # Order: disabled wins over currency, currency over ledger.
  {"label": "disabled and EUR and 1686", "ledger_account": "1686", "currency": "EUR", "enabled": False, "reason": "disabled"},
  {"label": "EUR and 1686", "ledger_account": "1686", "currency": "EUR", "enabled": True, "reason": "not_sek"},
]


class TestMakeCashAccountPrimary:
  async def test_swaps_the_primary_for_an_owner_logged_with_the_owner_as_actor(self, session: AsyncSession) -> None:
    user_id, company_id = await seed(session, "owner")
    source = await insert_cash_account(session, company_id, "1930", is_primary=True)
    target = await insert_cash_account(session, company_id, "1940")

    await as_user(session, user_id)
    result = await make_cash_account_primary(session, company_id, target)
    assert [{"id": str(result["id"]), "is_primary": result["is_primary"]}] == [{"id": target, "is_primary": True}]
    flags = await rows(session, "SELECT id::text, is_primary FROM public.cash_accounts WHERE company_id = :c ORDER BY ledger_account", c=company_id)
    assert flags == [{"id": source, "is_primary": False}, {"id": target, "is_primary": True}]
    assert [[r["user_id"], r["actor_type"]] for r in await routing_log(session, target)] == [[user_id, "user"]]

  async def test_is_a_no_op_on_the_account_that_is_already_primary_no_write_no_log_row(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    account = await insert_cash_account(session, company_id, "1930", is_primary=True)
    await as_service(session)
    await make_cash_account_primary(session, company_id, account)
    assert await routing_log(session, account) == []

  async def test_refuses_a_member_inside_the_function_whatever_the_route_said(self, session: AsyncSession) -> None:
    user_id, company_id = await seed(session, "member")
    await insert_cash_account(session, company_id, "1930", is_primary=True)
    target = await insert_cash_account(session, company_id, "1940")
    await as_user(session, user_id)
    refused = await refusal(session, make_cash_account_primary(session, company_id, target))
    assert refused.code == "42501"
    assert "CASH_ACCOUNT_PRIMARY_ADMIN_ONLY" in refused.message

  async def test_refuses_another_companys_account_as_not_found(self, session: AsyncSession) -> None:
    user_id, company_id = await seed(session)
    _, other_company_id = await seed(session)
    foreign = await insert_cash_account(session, other_company_id, "1940")
    await as_user(session, user_id)
    refused = await refusal(session, make_cash_account_primary(session, company_id, foreign))
    assert refused.code == "P0002"
    assert "CASH_ACCOUNT_NOT_FOUND" in refused.message

  # Each refusal, and the same cases through the UI-side mirror: the settings row must never offer a button the
  # database refuses, nor hide one it allows.
  @pytest.mark.parametrize("case", CASES, ids=[c["label"] for c in CASES])
  async def test_agrees_with_primary_ineligible_reason(self, session: AsyncSession, case: dict[str, Any]) -> None:
    _, company_id = await seed(session)
    previous = await insert_cash_account(session, company_id, "1930", is_primary=True)
    target = await insert_cash_account(session, company_id, case["ledger_account"], currency=case["currency"], enabled=case["enabled"])

    assert primary_ineligible_reason({"enabled": case["enabled"], "currency": case["currency"], "ledger_account": case["ledger_account"]}) == case["reason"]

    await as_service(session)
    if case["reason"] is None:
      await make_cash_account_primary(session, company_id, target)
    else:
      refused = await refusal(session, make_cash_account_primary(session, company_id, target))
      assert (refused.code, refused.message) == ("23514", f"CASH_ACCOUNT_PRIMARY_INELIGIBLE: {case['reason']}")

    assert await primary_ids(session, company_id) == [{"id": target if case["reason"] is None else previous}]

  # The window the TypeScript check had: a disable that commits between the eligibility read and the swap. Inside the
  # function there is no such gap.
  async def test_refuses_a_target_that_was_disabled_before_the_call_leaving_the_old_primary(self, session: AsyncSession) -> None:
    _, company_id = await seed(session)
    previous = await insert_cash_account(session, company_id, "1930", is_primary=True)
    target = await insert_cash_account(session, company_id, "1940")
    await session.execute(text("UPDATE public.cash_accounts SET enabled = false WHERE id = :id"), {"id": target})

    await as_service(session)
    refused = await refusal(session, make_cash_account_primary(session, company_id, target))
    assert refused.message == "CASH_ACCOUNT_PRIMARY_INELIGIBLE: disabled"
    assert await primary_ids(session, company_id) == [{"id": previous}]

  async def test_holds_the_row_lock_a_concurrent_disable_waits_then_no_longer_matches_its_own_predicate(self, scratch_engine: AsyncEngine) -> None:
    async with AsyncSession(scratch_engine, expire_on_commit=False) as seed_session:
      _, company_id = await seed(seed_session)
      await insert_cash_account(seed_session, company_id, "1930", is_primary=True)
      target = await insert_cash_account(seed_session, company_id, "1940")
      await seed_session.commit()

    async with AsyncSession(scratch_engine, expire_on_commit=False) as swapper, AsyncSession(scratch_engine, expire_on_commit=False) as disabler:
      await as_service(swapper)
      await make_cash_account_primary(swapper, company_id, target)

      # setEnabled(false)'s exact predicate, from another session. It blocks on the row the swap holds until that
      # transaction ends.
      pid = await backend_pid(disabler)
      disable = asyncio.create_task(
        disabler.execute(
          text("""UPDATE public.cash_accounts SET enabled = false
                   WHERE id = :id AND company_id = :c AND bank_connection_id IS NULL AND is_primary = false"""),
          {"id": target, "c": company_id},
        )
      )
      await wait_blocked(scratch_engine, pid)
      assert not disable.done()

      await swapper.commit()
      # READ COMMITTED re-checks the WHERE against the committed row: it is primary now, so the disable matches nothing.
      assert (await disable).rowcount == 0  # type: ignore[attr-defined]
      await disabler.commit()

    async with AsyncSession(scratch_engine) as reader:
      assert await rows(reader, "SELECT enabled, is_primary FROM public.cash_accounts WHERE id = :id", id=target) == [{"enabled": True, "is_primary": True}]


class TestSetCashAccountPrimaryIsUnchangedForSystemMerges:
  # upsertFromPsd2 and the twin heal carry the flag onto the row a merge keeps, and that row may be disabled or
  # non-SEK (38 such primaries in prod on 2026-09-21). The eligibility rule must not have leaked into this function.
  @pytest.mark.parametrize(
    ("enabled", "currency", "ledger_account"), [(False, "SEK", "1931"), (True, "USD", "1950")], ids=["a disabled row", "a non-SEK row"]
  )
  async def test_still_carries_the_flag_onto_the_row_and_the_move_is_logged(self, session: AsyncSession, enabled: bool, currency: str, ledger_account: str) -> None:
    _, company_id = await seed(session)
    source = await insert_cash_account(session, company_id, "1930", is_primary=True)
    keeper = await insert_cash_account(session, company_id, ledger_account, currency=currency, enabled=enabled)
    await as_service(session)
    await set_cash_account_primary(session, company_id, keeper)
    assert await primary_ids(session, company_id) == [{"id": keeper}]
    assert [r["actor_type"] for r in await routing_log(session, source)] == ["system"]
    assert [r["actor_type"] for r in await routing_log(session, keeper)] == ["system"]


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  with scratch_database(worker_id, "cash_accounts_routing_audit") as url:
    yield url


@pytest_asyncio.fixture
async def scratch_engine(scratch_url: str) -> AsyncIterator[AsyncEngine]:
  async with scratch_engine_for(scratch_url, "test_cash_accounts_routing_audit") as engine:
    yield engine
