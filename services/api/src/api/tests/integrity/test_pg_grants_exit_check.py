"""Port of tests/pg/grants-exit-check.pg.test.ts: the exit check of the Profiles and Suggestions design's step 4
(grants as suggestions), one walk through production code against the real schema:

  "An agent books the same counterparty the same way five times, each approved by the owner; the system proposes
   'Godkänn automatiskt nästa gång, upp till X kr?'; the agent cannot accept it, the owner does, in the app; the next
   bank line from that counterparty, staged by the agent, is booked at once with the grant on its receipt; one above
   the limit and one booked another way wait for a person; the owner sees the posting under 'Bokfört enligt regel',
   revokes the rule and gets the postings it let through; behandlingshistorik dates the rule and its revocation."

Every staging goes through the MCP tool gnubok_categorize_transaction and the dispatcher's grant door, every approval
through commitPendingOperation, the detector is the bus subscription, switched on with GRANT_SUGGESTIONS. None of that
is ported yet: the tool registry and the grant door are mcp's (mcp.api.04/07), commit, the suggestions and the grant
review and revocation agent's (agent.api.12/17/27), create_company_grant tenancy's and the behandlingshistorik
reports' (reports.api.03). The walk is written against their stubs and waits for them (needs_stub). The PostgREST shim
the TS ran through has no counterpart: the services take the session. GRANT_SUGGESTIONS is read as the setting of the
same name (env row GRANT_SUGGESTIONS, platform, not yet added).
"""

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.chart_seed import seed_chart_of_accounts
from api.agent.service import commit_pending_operation, list_open_suggestions, load_grant_review, run_event_detectors, stage_grant_revocation
from api.companies.service import create_company_grant
from api.mcp.service import apply_grant_door, execute_gnubok_tool
from api.reports.service import generate_behandlingshistorik
from api.settings import settings
from api.tests.fixtures.pg import scalar, seed_company, step
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.mcp.service.apply_grant_door")]


@dataclass(frozen=True, slots=True)
class World:
  user_id: UUID
  company_id: UUID
  fiscal_period_id: UUID
  api_key_id: UUID
  actor: dict[str, Any]


@pytest.fixture
def grant_suggestions(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  monkeypatch.setattr(settings, "GRANT_SUGGESTIONS", True, raising=False)
  return monkeypatch


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def seed_world(session: AsyncSession) -> World:
  s = await seed_company(session)
  await seed_chart_of_accounts(session, s.company_id, "aktiebolag")
  await run(
    session,
    """
    INSERT INTO company_settings (company_id, entity_type, vat_registered, accounting_method)
    VALUES (:c, 'aktiebolag', true, 'accrual')
    ON CONFLICT (company_id) DO UPDATE SET entity_type = 'aktiebolag', vat_registered = true
    """,
    c=s.company_id,
  )
  await run(
    session,
    "INSERT INTO cash_accounts (company_id, ledger_account, currency, is_primary, enabled, source) VALUES (:c, '1930', 'SEK', true, true, 'manual')",
    c=s.company_id,
  )
  api_key_id = uuid4()
  await run(
    session,
    """
    INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes)
    VALUES (:id, :u, :c, :h, 'gnubok_sk_test', 'Claude', NULL)
    """,
    id=api_key_id,
    u=s.user_id,
    c=s.company_id,
    h=uuid4().hex,
  )
  actor = {"type": "api_key", "id": str(api_key_id), "label": "Claude", "unattendedCommitLimit": None, "oauthKey": False, "serviceAccountId": None}
  return World(s.user_id, s.company_id, s.fiscal_period_id, api_key_id, actor)


async def bank_line(session: AsyncSession, w: World, on: str, amount: int = 119) -> UUID:
  transaction_id = uuid4()
  await run(
    session,
    """
    INSERT INTO transactions (id, company_id, user_id, currency, amount, amount_sek, date, description, merchant_name, category, cash_account_id)
    VALUES (:id, :c, :u, 'SEK', :a, :a, :d, 'SPOTIFY AB', 'Spotify AB', 'uncategorized',
            (SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'))
    """,
    id=transaction_id,
    c=w.company_id,
    u=w.user_id,
    a=-amount,
    d=date.fromisoformat(on),
  )
  return transaction_id


async def agent_stages(session: AsyncSession, w: World, transaction_id: UUID, **extra: Any) -> dict[str, Any]:
  """What the agent does: the MCP tool stages, the dispatcher's grant door decides."""
  args = {"transaction_id": str(transaction_id), "category": "expense_software", "vat_treatment": "standard_25", **extra}
  staged = await execute_gnubok_tool(session, "gnubok_categorize_transaction", args, str(w.company_id), str(w.user_id), w.actor)
  return await apply_grant_door(
    session,
    staged,
    tool_name="gnubok_categorize_transaction",
    tool_args=args,
    company_id=str(w.company_id),
    user_id=str(w.user_id),
    actor=w.actor,
  )


async def pending_operation(session: AsyncSession, operation_id: str) -> dict[str, Any]:
  row = (await session.execute(text("SELECT * FROM pending_operations WHERE id = :id"), {"id": operation_id})).one()
  return dict(row._mapping)


async def owner_approves(session: AsyncSession, w: World, operation_id: str) -> dict[str, Any]:
  """The owner approves in the app."""
  return await commit_pending_operation(
    session,
    w.user_id,
    w.company_id,
    await pending_operation(session, operation_id),
    commit_method="user_accept",
    actor={"type": "user", "label": "owner@example.se"},
  )


async def categorized_event(session: AsyncSession, w: World, transaction_id: UUID) -> dict[str, Any]:
  tx = (await session.execute(text("SELECT * FROM transactions WHERE id = :id"), {"id": transaction_id})).one()
  return {
    "type": "transaction.categorized",
    "payload": {"transaction": dict(tx._mapping), "account": "5420", "taxCode": "2641", "userId": str(w.user_id), "companyId": str(w.company_id)},
  }


class TestGrantsExitCheck:
  async def test_walks_the_whole_slice(self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch) -> None:
    w = await seed_world(session)

    # 1. Five bank lines from Spotify, each staged by the agent and approved by the owner. Nothing books on its own
    #    before a grant exists.
    last_transaction = uuid4()
    for i, amount in enumerate((119, 119, 129, 119, 139)):
      last_transaction = await bank_line(session, w, f"2026-0{i + 1}-03", amount)
      staged = await agent_stages(session, w, last_transaction)
      assert staged["staged"] is True
      assert isinstance(staged["operation_id"], str)
      assert "grant" not in staged
      assert (await pending_operation(session, staged["operation_id"]))["status"] == "pending"
      assert (await owner_approves(session, w, staged["operation_id"]))["status"] == "committed"

    # 2. The detector (bus subscription, and once more by hand: staging is idempotent per key) proposes the grant as
    #    a suggestion.
    await run_event_detectors(session, await categorized_event(session, w, last_transaction))
    open_ = await list_open_suggestions(session, w.company_id)
    assert len(open_) == 1
    assert open_[0]["detector"] == "grant-candidate"
    assert open_[0]["operation_type"] == "create_grant"
    assert open_[0]["title"] == "Godkänn Spotify AB automatiskt nästa gång, upp till 200 kr?"
    assert re.match(r"^Samma motpart bokad på samma sätt 5 gånger \(konto 5420, moms 25 %\)\.", open_[0]["reason"])
    suggestion = await pending_operation(session, open_[0]["pending_operation_id"])
    assert (suggestion["actor_type"], suggestion["risk_level"], suggestion["status"]) == ("system", "high", "pending")

    # 3. The agent cannot accept its own authority: approving with the owner's key is refused and the suggestion
    #    still waits.
    by_agent = await commit_pending_operation(
      session, w.user_id, w.company_id, suggestion, commit_method="api_key", actor={"type": "api_key", "label": "Claude"}
    )
    assert (by_agent["status"], by_agent["code"], by_agent["operation_status"]) == ("failed", "GRANT_NEEDS_PERSON", "pending")
    assert (await pending_operation(session, str(suggestion["id"])))["status"] == "pending"
    assert len(await list_open_suggestions(session, w.company_id)) == 1

    #    The owner says yes in Att göra, approving it as a person in the app.
    accepted = await owner_approves(session, w, str(suggestion["id"]))
    assert accepted["status"] == "committed"
    assert accepted["data"]["version"] == 1
    assert accepted["data"]["amount_limit_sek"] == 200
    assert accepted["data"]["superseded_grant_id"] is None
    grant_id = accepted["data"]["grant_id"]
    assert await list_open_suggestions(session, w.company_id) == []

    # 4. The next Spotify line, staged by the agent, books at once under the grant.
    sixth = await bank_line(session, w, "2026-06-03", 149)
    booked = await agent_stages(session, w, sixth)
    assert booked["staged"] is True
    assert booked["operation_status"] == "committed"
    grant = booked["grant"]
    assert (grant["applied"], grant["status"], grant["grant_id"], grant["grant_version"], grant["amount_sek"]) == (True, "committed", grant_id, 1, 149)
    assert booked["message"].startswith("Booked without approval under the company's rule")
    assert "approve" not in booked
    booked_op = await pending_operation(session, booked["operation_id"])
    assert booked_op["status"] == "committed"
    assert booked_op["result_data"]["grant"]["grant_id"] == grant_id
    assert booked_op["result_data"]["grant"]["grant_version"] == 1
    journal_entry_id = grant["journal_entry_id"]
    entry = (
      await session.execute(
        text("SELECT status, committed_actor_type, committed_actor_label, commit_method FROM journal_entries WHERE id = :id"), {"id": journal_entry_id}
      )
    ).one()
    assert tuple(entry) == ("posted", "api_key", "Claude", "api_key")
    receipt = (
      await session.execute(
        text("""
          SELECT kind, policy_version, confidence_band, actor_type FROM suggestion_log
           WHERE company_id = :c AND pending_operation_id = :op AND kind = 'operation'
        """),
        {"c": w.company_id, "op": booked_op["id"]},
      )
    ).all()
    assert [tuple(r) for r in receipt] == [("operation", f"grant.1;grant_id={grant_id};grant_version=1", "direct", "api_key")]
    use = (
      await session.execute(
        text("SELECT status, pattern_verified, journal_entry_id FROM company_grant_uses WHERE pending_operation_id = :op"), {"op": booked_op["id"]}
      )
    ).all()
    assert [(r.status, r.pattern_verified, str(r.journal_entry_id)) for r in use] == [("committed", True, str(journal_entry_id))]

    # 5. Above the limit, and booked another way: both wait for a person, as today.
    above = await agent_stages(session, w, await bank_line(session, w, "2026-06-10", 999))
    assert above["staged"] is True
    assert (above["grant"]["applied"], above["grant"]["reason"]) == (False, "above_limit")
    assert isinstance(above["approve"], dict)
    assert (await pending_operation(session, above["operation_id"]))["status"] == "pending"
    other_way = await agent_stages(session, w, await bank_line(session, w, "2026-06-11", 119), account_override="5410")
    assert other_way["staged"] is True
    assert (other_way["grant"]["applied"], other_way["grant"]["reason"]) == (False, "pattern_mismatch")
    assert (await pending_operation(session, other_way["operation_id"]))["status"] == "pending"

    # 6. The owner sees it under "Bokfört enligt regel".
    review = await load_grant_review(session, w.company_id)
    assert (review["paused"], review["has_active_grants"]) == (False, True)
    assert len(review["postings"]) == 1
    posting = review["postings"][0]
    assert (posting["grant_id"], posting["journal_entry_id"], posting["amount_sek"], posting["counterparty_label"], posting["entry_status"]) == (
      grant_id,
      journal_entry_id,
      149,
      "Spotify AB",
      "posted",
    )

    # 7. The owner revokes the rule: a staged revoke_grant, approved, answering what it let through.
    revocation = await stage_grant_revocation(session, company_id=w.company_id, user_id=w.user_id, user_label="owner@example.se", grant_id=grant_id)
    assert revocation["ok"] is True
    revoked = await owner_approves(session, w, revocation["operationId"])
    assert revoked["status"] == "committed"
    assert (revoked["data"]["grant_id"], revoked["data"]["changed"], revoked["data"]["postings_count"]) == (grant_id, True, 1)
    assert [(p["journal_entry_id"], p["amount_sek"]) for p in revoked["data"]["postings"]] == [(journal_entry_id, 149)]
    after_revoke = await agent_stages(session, w, await bank_line(session, w, "2026-06-20", 119))
    assert "grant" not in after_revoke
    assert (await pending_operation(session, after_revoke["operation_id"]))["status"] == "pending"

    # 8. Behandlingshistorik: the rule accepted and revoked as dated lines, the posting's decision naming the rule.
    report = await generate_behandlingshistorik(session, w.company_id, period_id=w.fiscal_period_id)
    assert report is not None
    accepted_event = next(e for e in report["events"] if e["code"] == "grant.accepted")
    assert accepted_event["category"] == "installningar"
    assert accepted_event["event"] == "Regel för automatisk bokföring godkänd"
    assert accepted_event["object"] == "Regel för automatisk bokföring: Spotify AB, upp till 200 kr"
    assert accepted_event["actor"]["type"] == "user"
    revoked_event = next(e for e in report["events"] if e["code"] == "grant.revoked")
    assert revoked_event["event"] == "Regel för automatisk bokföring återkallad"
    assert any(e["event"] == "Bokfört automatiskt enligt regel" for e in report["events"])

  async def test_turns_grants_that_exist_off_with_grant_suggestions_the_next_matching_line_waits_for_a_person(
    self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch
  ) -> None:
    w = await seed_world(session)
    created = await create_company_grant(
      session,
      w.company_id,
      w.user_id,
      "user",
      "owner@example.se",
      None,
      "categorize_transaction",
      "spotify",
      "Spotify AB",
      "out",
      "expense_software",
      "standard_25",
      None,
      "5420",
      ["1930", "2641", "5420"],
      Decimal(500),
      None,
      "any",
      None,
      {},
    )
    assert created["ok"] is True
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", False, raising=False)
    staged = await agent_stages(session, w, await bank_line(session, w, "2026-06-05", 119))
    assert "grant" not in staged
    assert (await pending_operation(session, staged["operation_id"]))["status"] == "pending"
    assert await scalar(session, "SELECT count(*)::int FROM company_grant_uses WHERE company_id = :c", c=w.company_id) == 0

    # Back on, the same kind of line books under the rule.
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", True, raising=False)
    booked = await agent_stages(session, w, await bank_line(session, w, "2026-06-06", 119))
    assert booked["operation_status"] == "committed"
    assert (booked["grant"]["applied"], booked["grant"]["status"]) == (True, "committed")

  async def test_stages_nothing_and_books_nothing_unattended_while_grant_suggestions_is_off_and_no_grant_exists(
    self, session: AsyncSession, grant_suggestions: pytest.MonkeyPatch
  ) -> None:
    grant_suggestions.setattr(settings, "GRANT_SUGGESTIONS", False, raising=False)
    w = await seed_world(session)
    last = uuid4()
    for i in range(5):
      last = await bank_line(session, w, f"2026-0{i + 1}-05", 119)
      staged = await agent_stages(session, w, last)
      assert "grant" not in staged
      assert (await owner_approves(session, w, staged["operation_id"]))["status"] == "committed"
    await run_event_detectors(session, await categorized_event(session, w, last))
    assert await list_open_suggestions(session, w.company_id) == []
    sixth = await agent_stages(session, w, await bank_line(session, w, "2026-06-05", 119))
    assert "grant" not in sixth
    assert (await pending_operation(session, sixth["operation_id"]))["status"] == "pending"
    assert await scalar(session, "SELECT count(*)::int FROM company_grants WHERE company_id = :c", c=w.company_id) == 0
