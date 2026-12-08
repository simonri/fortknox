"""Port of tests/pg/company-grants.pg.test.ts: company grants against the real schema (migrations
20261017100000-100500): the tables and their immutability, the create / revoke / pause / review writes and their
audit rows, and above all the claim gate that decides whether a staged bank-line categorization may go through
without a person. Every refusal the gate names is driven here, and for each the staged operation is asserted still
pending with no use recorded.

- run: the pending_operations CHECK, the company_grants_immutable guard (kept SQL; the grant inserted and revoked
  directly, as the guard sees any writer), the cascade with the company row, the scoped read of a company's grants,
  and the suggestion decision (sync_company_suggestion_decision, kept SQL) for a grant suggestion staged as
  stage_company_suggestion stages it.
- run (tenancy gate): the members-read policies on company_grants, company_grant_uses and company_grant_settings are
  the CompanyScoped hook (api.companies.scoping.company_scope).
- needs_stub: everything driven through the grant RPCs. They are python_service and every caller is agent's
  (src/lib/grants/*, the pending-operations commit, the grant-candidate detector), so the cases run against the stubs
  in api.agent.service (DECISIONS tenancy.tests.02). The counterparty-identity case keeps its grant_counterparty_key
  half; its grant_names_counterparty half compared the SQL copy with namesCounterparty(), and Fortknox has the one
  Python implementation (api.bookkeeping.counterparty_templates.names_counterparty), so there is nothing to compare.
- not ported (database-role halves): the browser session's refused direct writes ("permission denied" on the grant
  tables) and the anon/authenticated privilege checks. Fortknox has no client database role (PLAN 4.1 step 4,
  DECISIONS platform.tests.01). The SET LOCAL ROLE authenticated commits of the kill switch and the review become the
  RPC called as the owner (app.user_id).
"""

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.service import (
  claim_company_grant,
  company_grant_candidate,
  complete_company_grant_use,
  create_company_grant,
  grant_counterparty_key,
  list_company_grant_postings,
  mark_company_grant_uses_reviewed,
  release_company_grant_use,
  revoke_company_grant,
  set_company_grants_paused,
)
from api.companies.scoping import company_scope
from api.models.tenancy import CompanyGrant, CompanyGrantSetting, CompanyGrantUse
from api.money import round_ore, to_double
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company_member, insert_posted_journal_entry, insert_user, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

GRANT_RPCS = pytest.mark.needs_stub("api.agent.service.create_company_grant")
CLAIM = pytest.mark.needs_stub("api.agent.service.claim_company_grant")
REVOKE = pytest.mark.needs_stub("api.agent.service.revoke_company_grant")

SPOTIFY_LINES: list[dict[str, Any]] = [
  {"account_number": "6540", "debit_amount": Decimal("95.2"), "credit_amount": 0, "description": ""},
  {"account_number": "2641", "debit_amount": Decimal("23.8"), "credit_amount": 0, "description": ""},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 119, "description": ""},
]

SPOTIFY_ENTRY = (Line("6540", debit_amount="95.2"), Line("2641", debit_amount="23.8"), Line("1930", credit_amount=119))


def to_json(value: Any) -> str:
  """JSON as the TS wrote it: money as JSON numbers."""
  return json.dumps(value, default=lambda v: to_double(v) if isinstance(v, Decimal) else str(v))


@dataclass
class World:
  seeded: Seeded
  api_key_id: UUID
  voucher: int = 0

  @property
  def user_id(self) -> UUID:
    return self.seeded.user_id

  @property
  def company_id(self) -> UUID:
    return self.seeded.company_id

  def next_voucher(self) -> int:
    self.voucher += 1
    return self.voucher


async def insert_key(
  session: AsyncSession, user_id: UUID, company_id: UUID, *, limit: int | None = None, service_account_id: UUID | None = None, mode: str = "live"
) -> UUID:
  key_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes, unattended_commit_limit, service_account_id, mode)
      VALUES (:id, :u, :c, :h, 'gnubok_sk_test', 'Agent key', NULL, :l, :sa, :m)
    """),
    {"id": key_id, "u": user_id, "c": company_id, "h": uuid4().hex, "l": limit, "sa": service_account_id, "m": mode},
  )
  return key_id


async def seed_world(session: AsyncSession, *, key_limit: int | None = None) -> World:
  seeded = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
      SELECT :u, :c, n, 'Grant test', c, t, b FROM (VALUES
        ('1930', 1, 'asset', 'debit'), ('2641', 2, 'liability', 'debit'), ('6540', 6, 'expense', 'debit'),
        ('5410', 5, 'expense', 'debit')) AS a(n, c, t, b)
    """),
    {"u": seeded.user_id, "c": seeded.company_id},
  )
  return World(seeded, await insert_key(session, seeded.user_id, seeded.company_id, limit=key_limit))


_UNSET: Any = object()


async def insert_tx(
  session: AsyncSession, w: World, *, merchant: str | None = _UNSET, description: str = "SPOTIFY AB", amount: int = -119, on: date = date(2026, 6, 1)
) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, company_id, user_id, currency, amount, date, description, merchant_name, category)
      VALUES (:id, :c, :u, 'SEK', :a, :d, :desc, :m, 'uncategorized')
    """),
    {"id": tx_id, "c": w.company_id, "u": w.user_id, "a": amount, "d": on, "desc": description, "m": "Spotify AB" if merchant is _UNSET else merchant},
  )
  return tx_id


def lines_for(amount: int, account: str = "6540") -> list[dict[str, Any]]:
  net = round_ore(Decimal(amount) / Decimal("1.25"))
  vat = round_ore(Decimal(amount) - net)
  return [
    {"account_number": account, "debit_amount": net, "credit_amount": 0, "description": ""},
    {"account_number": "2641", "debit_amount": vat, "credit_amount": 0, "description": ""},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": amount, "description": ""},
  ]


async def stage_categorize(
  session: AsyncSession,
  w: World,
  tx_id: UUID,
  *,
  params: dict[str, Any] | None = None,
  lines: list[dict[str, Any]] | None = None,
  debit_account: str = "6540",
  on: str = "2026-06-01",
  actor_type: str = "api_key",
  actor_id: UUID | None = _UNSET,
  status: str = "pending",
  preview: dict[str, Any] | None = None,
) -> UUID:
  op_id = uuid4()
  all_params = {
    "transaction_id": str(tx_id),
    "category": "expense_software",
    "vat_treatment": "standard_25",
    "vat_amount": None,
    "account_override": None,
    "notes": None,
    "allow_duplicate": False,
    **(params or {}),
  }
  preview_data = {
    "debit_account": debit_account,
    "credit_account": "1930",
    "amount": 119,
    "currency": "SEK",
    "date": on,
    "lines": lines if lines is not None else SPOTIFY_LINES,
    "vat_lines": [],
    "category": "expense_software",
    **(preview or {}),
  }
  await session.execute(
    text("""
      INSERT INTO pending_operations (id, company_id, user_id, operation_type, title, params, preview_data, actor_type, actor_id, actor_label,
                                      risk_level, status)
      VALUES (:id, :c, :u, 'categorize_transaction', 'Kategorisera: Spotify', CAST(:p AS jsonb), CAST(:pv AS jsonb), :at, :aid, 'Agent key', 'medium', :s)
    """),
    {
      "id": op_id,
      "c": w.company_id,
      "u": w.user_id,
      "p": to_json(all_params),
      "pv": to_json(preview_data),
      "at": actor_type,
      "aid": w.api_key_id if actor_id is _UNSET else actor_id,
      "s": status,
    },
  )
  return op_id


async def create_grant(
  session: AsyncSession,
  w: World,
  *,
  decided_by: UUID | None = None,
  actor_type: str | None = "user",
  key: str = "spotify",
  account: str = "6540",
  lines: list[str] | None = None,
  limit: int = 500,
  monthly: int | None = None,
  scope: str = "any",
  credential_id: UUID | None = None,
  vat: str | None = "standard_25",
  category: str = "expense_software",
) -> dict[str, Any]:
  # The person approving in the app ('user') is the only actor that may accept a grant.
  return await create_company_grant(
    session,
    w.company_id,
    decided_by or w.user_id,
    actor_type,
    "anna@example.se",
    None,
    "categorize_transaction",
    key,
    "Spotify AB",
    "out",
    category,
    vat,
    None,
    account,
    lines if lines is not None else ["1930", "2641", "6540"],
    limit,
    monthly,
    scope,
    credential_id,
    {"booking_count": 5},
  )


async def claim(session: AsyncSession, operation_id: UUID, api_key_id: UUID) -> dict[str, Any]:
  return await claim_company_grant(session, operation_id, api_key_id)


async def expect_refused(session: AsyncSession, operation_id: UUID, api_key_id: UUID, reason: str) -> None:
  """A refusal leaves the operation pending and writes no use."""
  result = await claim(session, operation_id, api_key_id)
  assert (result["matched"], result["reason"]) == (False, reason)
  assert await scalar(session, "SELECT status FROM pending_operations WHERE id = :id", id=operation_id) == "pending"
  assert await scalar(session, "SELECT count(*) FROM company_grant_uses WHERE pending_operation_id = :id", id=operation_id) == 0


def matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
  """toMatchObject on the top-level keys."""
  return {k: actual.get(k) for k in expected} == expected


async def insert_grant_row(session: AsyncSession, company_id: UUID, user_id: UUID) -> UUID:
  """A grant written directly: what is under test is the guard, not the RPC."""
  return await scalar(
    session,
    """
    INSERT INTO company_grants (company_id, operation_type, counterparty_key, counterparty_label, version, direction, category,
                                vat_treatment, account_number, line_accounts, amount_limit_sek, accepted_by, accepted_actor_type)
    VALUES (:c, 'categorize_transaction', 'spotify', 'Spotify AB', 1, 'out', 'expense_software', 'standard_25', '6540',
            ARRAY['1930','2641','6540'], 500, :u, 'user')
    RETURNING id
    """,
    c=company_id,
    u=user_id,
  )


class TestTablesAndImmutability:
  async def test_accepts_the_two_operation_types_in_the_pending_operations_check(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    for op_type in ["create_grant", "revoke_grant"]:
      await session.execute(
        text("INSERT INTO pending_operations (user_id, company_id, operation_type, title) VALUES (:u, :c, :t, 't')"),
        {"u": w.user_id, "c": w.company_id, "t": op_type},
      )

  async def test_lets_members_read_their_company_grants_and_not_another_companys(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant_id = await insert_grant_row(session, w.company_id, w.user_id)
    await session.execute(text("INSERT INTO company_grant_settings (company_id, paused) VALUES (:c, false)"), {"c": w.company_id})
    outsider = await seed_world(session)

    async with company_scope(session, w.user_id, w.company_id):
      keys = (await session.execute(select(CompanyGrant.counterparty_key).where(CompanyGrant.company_id == w.company_id))).scalars().all()
      settings = (await session.execute(select(CompanyGrantSetting.company_id))).scalars().all()
    assert keys == ["spotify"]
    assert settings == [w.company_id]
    async with company_scope(session, outsider.user_id, outsider.company_id):
      seen = (await session.execute(select(CompanyGrant.id).where(CompanyGrant.id == grant_id))).all()
      uses = (await session.execute(select(CompanyGrantUse.id).where(CompanyGrantUse.company_id == w.company_id))).all()
      settings = (await session.execute(select(CompanyGrantSetting.company_id).where(CompanyGrantSetting.company_id == w.company_id))).all()
    assert (seen, uses, settings) == ([], [], [])

  @pytest.mark.needs_stub("api.agent.service.list_company_grant_postings")
  @GRANT_RPCS
  async def test_an_outsider_lists_no_postings_of_the_company(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    assert matches(await create_grant(session, w), {"ok": True, "version": 1})
    outsider = await seed_world(session)
    async with as_user(session, outsider.user_id):
      assert await list_company_grant_postings(session, w.company_id, False, 50) == []

  async def test_never_changes_a_grant_in_place_never_deletes_it_and_keeps_a_revocation_final(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant_id = await insert_grant_row(session, w.company_id, w.user_id)
    async with refused(session, "dated rule"):
      await session.execute(text("UPDATE company_grants SET amount_limit_sek = 99999 WHERE id = :id"), {"id": grant_id})
    async with refused(session, "never deleted"):
      await session.execute(text("DELETE FROM company_grants WHERE id = :id"), {"id": grant_id})
    await session.execute(
      text("UPDATE company_grants SET revoked_at = now(), revoked_by = :u, revoked_reason = 'revoked' WHERE id = :id"), {"id": grant_id, "u": w.user_id}
    )
    async with refused(session, "stays revoked"):
      await session.execute(text("UPDATE company_grants SET revoked_at = NULL, revoked_reason = NULL WHERE id = :id"), {"id": grant_id})

  async def test_goes_with_its_company_when_the_company_row_itself_is_deleted_and_only_then(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = uuid4()
    await session.execute(
      text("INSERT INTO companies (id, name, entity_type, created_by) VALUES (:id, 'Sandbox AB', 'aktiebolag', :u)"), {"id": company_id, "u": user_id}
    )
    await insert_grant_row(session, company_id, user_id)
    async with refused(session, "never deleted"):
      await session.execute(text("DELETE FROM company_grants WHERE company_id = :c"), {"c": company_id})
    await session.execute(text("DELETE FROM companies WHERE id = :c"), {"c": company_id})
    assert await scalar(session, "SELECT count(*) FROM company_grants WHERE company_id = :c", c=company_id) == 0


@GRANT_RPCS
class TestCreateAndRevoke:
  async def test_refuses_a_member_who_is_not_owner_or_admin(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    member = await insert_user(session)
    await insert_company_member(session, w.company_id, member, "member")
    assert await create_grant(session, w, decided_by=member) == {"ok": False, "code": "GRANT_ADMIN_REQUIRED"}

  async def test_accepts_a_grant_only_as_the_person_in_the_app(self, session: AsyncSession) -> None:
    # An owner's key, the OAuth connector, the in-app assistant, a service account and no actor are refused.
    w = await seed_world(session)
    for actor_type in ["api_key", "mcp_oauth", "agent_chat", "service_account", "cron", "system", "", None]:
      assert await create_grant(session, w, actor_type=actor_type) == {"ok": False, "code": "GRANT_NEEDS_PERSON"}, actor_type
    assert await scalar(session, "SELECT count(*) FROM company_grants WHERE company_id = :c", c=w.company_id) == 0
    assert matches(await create_grant(session, w), {"ok": True, "version": 1})

  async def test_refuses_a_counterparty_without_identity_an_inactive_account_and_an_unknown_credential(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    for key in ["internet bet", "paypal", "swish", "x"]:
      assert await create_grant(session, w, key=key) == {"ok": False, "code": "GRANT_UNKNOWN_COUNTERPARTY"}
    assert matches(await create_grant(session, w, account="6999", lines=["1930", "6999"]), {"ok": False, "code": "GRANT_ACCOUNT_INACTIVE"})
    assert await create_grant(session, w, scope="api_key", credential_id=uuid4()) == {"ok": False, "code": "GRANT_CREDENTIAL_UNKNOWN"}
    assert matches(await create_grant(session, w, lines=["1930", "2641"]), {"ok": False, "code": "GRANT_INVALID", "field": "line_accounts"})

  async def test_creates_version_1_with_an_audit_row_and_a_second_decision_supersedes_it_as_version_2(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    first = await create_grant(session, w, limit=300)
    second = await create_grant(session, w, limit=400)
    assert matches(first, {"ok": True, "version": 1, "superseded_grant_id": None})
    assert matches(second, {"ok": True, "version": 2, "superseded_grant_id": first["grant_id"]})

    rows = (
      await session.execute(
        text("""
          SELECT version, revoked_reason, amount_limit_sek AS limit, accepted_by, accepted_actor_type, line_accounts
            FROM company_grants WHERE company_id = :c ORDER BY version
        """),
        {"c": w.company_id},
      )
    ).all()
    assert [tuple(r) for r in rows] == [
      (1, "superseded", Decimal(300), w.user_id, "user", ["1930", "2641", "6540"]),
      (2, None, Decimal(400), w.user_id, "user", ["1930", "2641", "6540"]),
    ]
    audit = (
      await session.execute(
        text("SELECT action, actor_type, actor_label FROM audit_log WHERE company_id = :c AND table_name = 'company_grants'"), {"c": w.company_id}
      )
    ).all()
    assert sorted(a.action for a in audit) == ["INSERT", "INSERT", "UPDATE"]
    assert all(a.actor_type == "user" and a.actor_label == "anna@example.se" for a in audit)

  @CLAIM
  @REVOKE
  @pytest.mark.needs_stub("api.agent.service.complete_company_grant_use")
  async def test_revokes_once_answers_the_postings_the_grant_let_through_and_a_second_revoke_changes_nothing(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant = await create_grant(session, w)
    op = await stage_categorize(session, w, await insert_tx(session, w))
    claimed = await claim(session, op, w.api_key_id)
    assert claimed["matched"] is True
    entry = await insert_posted_journal_entry(session, w.seeded, voucher_number=w.next_voucher(), lines=SPOTIFY_ENTRY)
    await complete_company_grant_use(session, claimed["use_id"], entry)

    revoked = await revoke_company_grant(session, w.company_id, grant["grant_id"], w.user_id, "user", "anna@example.se")
    assert matches(revoked, {"ok": True, "unchanged": False, "revoked_reason": "revoked", "postings_count": 1})
    assert len(revoked["postings"]) == 1
    assert matches(revoked["postings"][0], {"use_id": claimed["use_id"], "journal_entry_id": entry, "amount_sek": 119, "entry_status": "posted"})
    again = await revoke_company_grant(session, w.company_id, grant["grant_id"], w.user_id)
    assert matches(again, {"ok": True, "unchanged": True, "postings_count": 1})
    n = await scalar(session, "SELECT count(*) FROM audit_log WHERE company_id = :c AND table_name = 'company_grants' AND action = 'UPDATE'", c=w.company_id)
    assert n == 1
    late = await claim(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id)
    assert matches(late, {"matched": False, "reason": "no_grant"})


@GRANT_RPCS
@CLAIM
class TestClaimExactMatchOnly:
  async def test_matches_an_exact_staging_records_a_claimed_use_and_leaves_the_operation_for_the_commit(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant = await create_grant(session, w)
    tx = await insert_tx(session, w)
    op = await stage_categorize(session, w, tx)
    result = await claim(session, op, w.api_key_id)
    assert matches(result, {"matched": True, "company_id": w.company_id, "grant_id": grant["grant_id"], "grant_version": 1, "amount_sek": 119})
    row = (
      await session.execute(
        text("""
          SELECT u.status, u.amount_sek AS amount, u.entry_date::text AS date, u.api_key_id, p.status AS op_status
            FROM company_grant_uses u JOIN pending_operations p ON p.id = u.pending_operation_id WHERE u.id = :id
        """),
        {"id": result["use_id"]},
      )
    ).one()
    assert tuple(row) == ("claimed", Decimal(119), "2026-06-01", w.api_key_id, "pending")
    # The same bank line cannot be claimed twice while the first claim is live.
    again = await stage_categorize(session, w, tx)
    await expect_refused(session, again, w.api_key_id, "transaction_already_claimed")

  async def test_a_non_matching_staging_stays_pending(self, session: AsyncSession) -> None:
    # Another account, VAT treatment, category or set of accounts.
    w = await seed_world(session)
    await create_grant(session, w)
    k = w.api_key_id
    await expect_refused(
      session, await stage_categorize(session, w, await insert_tx(session, w), debit_account="5410", lines=lines_for(119, "5410")), k, "pattern_mismatch"
    )
    await expect_refused(
      session, await stage_categorize(session, w, await insert_tx(session, w), params={"vat_treatment": "reduced_12"}), k, "pattern_mismatch"
    )
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), params={"category": "expense_office"}), k, "pattern_mismatch")
    two_lines = [{"account_number": "6540", "debit_amount": 119, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 119}]
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), lines=two_lines), k, "pattern_mismatch")
    # Money in for a grant on money out.
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w, amount=119)), k, "pattern_mismatch")

  async def test_an_amount_above_the_limit_stays_pending(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w, limit=100)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "above_limit")

  async def test_the_keys_unattended_ceiling_still_wins_over_a_higher_grant_limit(self, session: AsyncSession) -> None:
    w = await seed_world(session, key_limit=100)
    await create_grant(session, w, limit=500)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "above_unattended_limit")

  @REVOKE
  async def test_a_revoked_grant_stops_applying(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    grant = await create_grant(session, w)
    # A second grant keeps the company "with grants", so the refusal is about this counterparty.
    await create_grant(session, w, key="telia")
    await revoke_company_grant(session, w.company_id, grant["grant_id"], w.user_id)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "no_grant_for_counterparty")

  async def test_a_period_locked_date_stays_pending(self, session: AsyncSession) -> None:
    # Locked period, closed period, company lock date, no period.
    w = await seed_world(session)
    await create_grant(session, w)
    period = {"id": w.seeded.fiscal_period_id}
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), period)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE fiscal_periods SET locked_at = NULL, is_closed = true, closed_at = now() WHERE id = :id"), period)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE fiscal_periods SET is_closed = false, closed_at = NULL WHERE id = :id"), period)
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, bookkeeping_locked_through) VALUES (:c, '2026-06-30')
        ON CONFLICT (company_id) DO UPDATE SET bookkeeping_locked_through = EXCLUDED.bookkeeping_locked_through
      """),
      {"c": w.company_id},
    )
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "period_locked")
    await session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c"), {"c": w.company_id})
    outside = await insert_tx(session, w, on=date(2027, 2, 1))
    await expect_refused(session, await stage_categorize(session, w, outside, on="2027-02-01"), w.api_key_id, "period_locked")

  @pytest.mark.needs_stub("api.agent.service.set_company_grants_paused")
  async def test_the_kill_switch_stops_all_grants_set_by_an_owner_or_admin_only(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w)
    member = await insert_user(session)
    await insert_company_member(session, w.company_id, member, "member")
    async with as_user(session, member):
      assert await set_company_grants_paused(session, w.company_id, True) == {"ok": False, "code": "GRANT_ADMIN_REQUIRED"}

    async with as_user(session, w.user_id):
      assert matches(await set_company_grants_paused(session, w.company_id, True), {"ok": True, "unchanged": False, "paused": True})
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "paused")
    audit = (
      await session.execute(
        text("SELECT action, description FROM audit_log WHERE company_id = :c AND table_name = 'company_grant_settings'"), {"c": w.company_id}
      )
    ).all()
    assert [tuple(a) for a in audit] == [("INSERT", "All grants paused")]

  async def test_refuses_what_the_agent_asked_for_beyond_the_plain_booking(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w)
    k = w.api_key_id
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), params={"allow_duplicate": True}), k, "allow_duplicate")
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), params={"vat_amount": 20}), k, "vat_amount_override")
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), params={"dimensions": {"6": "P1"}}), k, "dimensions")

  async def test_holds_a_row_whose_booking_changes_a_filed_momsdeklaration_for_a_person(self, session: AsyncSession) -> None:
    # ... and books the same row without the note.
    w = await seed_world(session)
    await create_grant(session, w)
    # What the staging folds in beside its note (lib/pending-operations/staged-advisories.ts).
    filed = {
      "compliance_warning": "Momsdeklarationen för 2026-Q2 är redan inlämnad (2026-08-12), och bokningen ändrar underlaget för den.",
      "filed_vat_periods": [
        {
          "tax_period": "2026-Q2",
          "period_start": "2026-04-01",
          "period_end": "2026-06-30",
          "filed_on": "2026-08-12",
          "rutor_change": {"ruta48": Decimal("23.8")},
        }
      ],
    }
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), preview=filed), w.api_key_id, "filed_vat_period")
    # The other advisories alone do not hold a bank line, as before.
    plain = await stage_categorize(session, w, await insert_tx(session, w), preview={"compliance_warning": filed["compliance_warning"]})
    assert (await claim(session, plain, w.api_key_id))["matched"] is True

  async def test_never_applies_to_an_unknown_counterparty_an_already_booked_line_or_a_staging_by_anyone_but_this_live_key(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w)
    k = w.api_key_id
    await expect_refused(
      session, await stage_categorize(session, w, await insert_tx(session, w, merchant=None, description="INTERNET BET 4")), k, "unknown_counterparty"
    )
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w, merchant="PAYPAL")), k, "unknown_counterparty")
    booked = await insert_tx(session, w)
    await session.execute(text("UPDATE transactions SET is_business = true WHERE id = :id"), {"id": booked})
    await expect_refused(session, await stage_categorize(session, w, booked), k, "transaction_already_booked")
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), actor_type="user", actor_id=None), k, "not_a_key_credential")
    other_key = await insert_key(session, w.user_id, w.company_id)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), other_key, "credential_mismatch")
    test_key = await insert_key(session, w.user_id, w.company_id, mode="test")
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w), actor_id=test_key), test_key, "credential_not_live")
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :id"), {"id": k})
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), k, "credential_revoked")

  async def test_a_grant_naming_a_service_account_applies_to_that_account_only(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    service_account_id = await scalar(
      session,
      "INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, 'Bokföringsagent', :u, :u) RETURNING id",
      c=w.company_id,
      u=w.user_id,
    )
    account_key = await insert_key(session, w.user_id, w.company_id, service_account_id=service_account_id)
    await create_grant(session, w, scope="service_account", credential_id=service_account_id)
    await expect_refused(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id, "credential_not_allowed")
    op = await stage_categorize(session, w, await insert_tx(session, w), actor_type="service_account", actor_id=account_key)
    assert (await claim(session, op, account_key))["matched"] is True

  @pytest.mark.needs_stub("api.agent.service.release_company_grant_use")
  async def test_the_monthly_limit_counts_committed_and_live_claimed_uses_of_the_posting_month_and_not_released_ones(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w, limit=150, monthly=200)
    k = w.api_key_id
    first = await claim(session, await stage_categorize(session, w, await insert_tx(session, w)), k)
    assert first["matched"] is True
    mid_june = await stage_categorize(session, w, await insert_tx(session, w, on=date(2026, 6, 15)), on="2026-06-15")
    await expect_refused(session, mid_june, k, "above_monthly_limit")
    july = await claim(session, await stage_categorize(session, w, await insert_tx(session, w, on=date(2026, 7, 2)), on="2026-07-02"), k)
    assert july["matched"] is True
    await release_company_grant_use(session, first["use_id"], "commit_refused")
    row = (await session.execute(text("SELECT status, release_reason FROM company_grant_uses WHERE id = :id"), {"id": first["use_id"]})).one()
    assert tuple(row) == ("released", "commit_refused")
    late_june = await claim(session, await stage_categorize(session, w, await insert_tx(session, w, on=date(2026, 6, 20)), on="2026-06-20"), k)
    assert late_june["matched"] is True

  async def test_answers_no_grant_for_a_company_without_grants_before_any_lock(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    assert await claim(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id) == {"matched": False, "reason": "no_grant"}
    assert await claim(session, uuid4(), w.api_key_id) == {"matched": False, "reason": "operation_not_found"}


@GRANT_RPCS
@CLAIM
@pytest.mark.needs_stub("api.agent.service.complete_company_grant_use")
class TestAfterTheCommit:
  @pytest.mark.needs_stub("api.agent.service.list_company_grant_postings")
  @pytest.mark.needs_stub("api.agent.service.mark_company_grant_uses_reviewed")
  async def test_completes_with_the_verifikat_verifies_it_against_the_rule_lists_it_until_a_member_marks_it_reviewed(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w)
    claimed = await claim(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id)
    entry = await insert_posted_journal_entry(session, w.seeded, voucher_number=w.next_voucher(), lines=SPOTIFY_ENTRY)
    assert await complete_company_grant_use(session, claimed["use_id"], entry) == {"ok": True, "unchanged": False, "pattern_verified": True}

    async with as_user(session, w.user_id):
      listed = await list_company_grant_postings(session, w.company_id)
    assert [{k: r[k] for k in ("use_id", "journal_entry_id", "amount_sek", "pattern_verified")} for r in listed] == [
      {"use_id": claimed["use_id"], "journal_entry_id": entry, "amount_sek": 119, "pattern_verified": True}
    ]

    viewer = await insert_user(session)
    await insert_company_member(session, w.company_id, viewer, "viewer")
    async with as_user(session, viewer):
      assert await mark_company_grant_uses_reviewed(session, w.company_id, [claimed["use_id"]]) == {"ok": False, "code": "GRANT_REVIEW_FORBIDDEN"}
    async with as_user(session, w.user_id):
      assert await mark_company_grant_uses_reviewed(session, w.company_id, [claimed["use_id"]]) == {"ok": True, "reviewed": 1}
      assert await list_company_grant_postings(session, w.company_id) == []

  async def test_flags_a_posted_verifikat_that_does_not_touch_exactly_the_rule_accounts(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    await create_grant(session, w)
    claimed = await claim(session, await stage_categorize(session, w, await insert_tx(session, w)), w.api_key_id)
    entry = await insert_posted_journal_entry(
      session, w.seeded, voucher_number=w.next_voucher(), lines=(Line("5410", debit_amount=119), Line("1930", credit_amount=119))
    )
    result = await complete_company_grant_use(session, claimed["use_id"], entry)
    assert (result["ok"], result["pattern_verified"]) == (True, False)


class TestCounterpartyIdentity:
  @pytest.mark.needs_stub("api.agent.service.grant_counterparty_key")
  async def test_keys_stay_stable(self) -> None:
    for key in ["spotify", "telia sverige", "ica maxi"]:
      assert grant_counterparty_key(key, None, None) == key
    assert (
      grant_counterparty_key("Spotify AB", None, "x"),
      grant_counterparty_key(None, None, "PAYPAL"),
      grant_counterparty_key("", "INTERNET BET 4", "x"),
      grant_counterparty_key(None, None, "PAYPAL *SPOTIFY"),
    ) == ("spotify", "", "", "spotify")


@GRANT_RPCS
@pytest.mark.needs_stub("api.agent.service.company_grant_candidate")
class TestCompanyGrantCandidate:
  async def approved_booking(self, session: AsyncSession, w: World, *, account: str = "6540", amount: int = 119, on: date = date(2026, 5, 1)) -> UUID:
    tx = await insert_tx(session, w, amount=-amount, on=on)
    lines = lines_for(amount, account)
    op = await stage_categorize(session, w, tx, debit_account=account, lines=lines, on=on.isoformat())
    # Posted after the operation was staged, on the database clock.
    committed_at = await scalar(session, "SELECT now() + interval '1 second'")
    entry = await insert_posted_journal_entry(
      session,
      w.seeded,
      voucher_number=w.next_voucher(),
      entry_date=on,
      committed_at=committed_at,
      lines=tuple(Line(ln["account_number"], debit_amount=ln["debit_amount"], credit_amount=ln["credit_amount"]) for ln in lines),
    )
    await session.execute(
      text("UPDATE transactions SET journal_entry_id = :e, is_business = true, category = 'expense_software' WHERE id = :id"), {"id": tx, "e": entry}
    )
    await session.execute(
      text("""
        UPDATE pending_operations SET status = 'committed', resolved_at = now(), result_data = jsonb_build_object('journal_entry_id', CAST(:e AS text))
         WHERE id = :id
      """),
      {"id": op, "e": str(entry)},
    )
    return tx

  async def test_proposes_after_five_approved_bookings_the_same_way_with_the_evidence(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    last = uuid4()
    for i, amount in enumerate([119, 119, 129, 119, 139]):
      last = await self.approved_booking(session, w, amount=amount, on=date(2026, i + 1, 3))
    assert await company_grant_candidate(session, w.company_id, last, 5) == {
      "candidate": True,
      "counterparty_key": "spotify",
      "counterparty_label": "Spotify AB",
      "pattern": {
        "direction": "out",
        "category": "expense_software",
        "vat_treatment": "standard_25",
        "reverse_charge_kind": None,
        "account_number": "6540",
        "line_accounts": ["1930", "2641", "6540"],
      },
      "booking_count": 5,
      "max_amount_sek": 139,
      "last_booked": "2026-05-03",
    }

  async def test_does_not_propose_with_four_with_one_booked_another_way_with_an_active_grant_or_while_paused(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    last = uuid4()
    for _ in range(4):
      last = await self.approved_booking(session, w)
    assert matches(await company_grant_candidate(session, w.company_id, last, 5), {"candidate": False, "reason": "not_enough", "booking_count": 4})
    last = await self.approved_booking(session, w, account="5410")
    assert matches(await company_grant_candidate(session, w.company_id, last, 5), {"candidate": False, "reason": "not_consistent"})
    last = await self.approved_booking(session, w)
    for _ in range(4):
      last = await self.approved_booking(session, w)
    assert (await company_grant_candidate(session, w.company_id, last, 5))["candidate"] is True
    await create_grant(session, w)
    assert matches(await company_grant_candidate(session, w.company_id, last, 5), {"candidate": False, "reason": "has_grant"})


class TestTheSuggestionDecisionFollowsCreateGrant:
  async def test_visa_aldrig_on_a_grant_suggestion_declines_it_for_good(self, session: AsyncSession) -> None:
    w = await seed_world(session)
    key = "create_grant:cp-0123456789abcdef"
    # What stage_company_suggestion writes (agent's python_service): the system's operation, then the open suggestion.
    op_id = await scalar(
      session,
      """
      INSERT INTO pending_operations (company_id, user_id, operation_type, title, params, preview_data, actor_type, actor_label, risk_level)
      VALUES (:c, :u, 'create_grant', 'Godkänn Spotify AB automatiskt?', jsonb_build_object('suggestion_key', CAST(:k AS text)), '{}'::jsonb,
              'system', 'Accounted', 'high')
      RETURNING id
      """,
      c=w.company_id,
      u=w.user_id,
      k=key,
    )
    await session.execute(
      text("""
        INSERT INTO company_suggestions (company_id, suggestion_key, detector, state, rank, pending_operation_id)
        VALUES (:c, :k, 'grant-candidate', 'open', 15, :op)
      """),
      {"c": w.company_id, "k": key, "op": op_id},
    )
    await session.execute(
      text("UPDATE pending_operations SET status = 'rejected', rejection_category = 'other', rejection_reason = 'Visa aldrig' WHERE id = :id"), {"id": op_id}
    )
    assert await scalar(session, "SELECT state FROM company_suggestions WHERE company_id = :c AND suggestion_key = :k", c=w.company_id, k=key) == "declined"
