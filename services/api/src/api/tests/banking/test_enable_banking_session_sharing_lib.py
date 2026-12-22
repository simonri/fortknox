"""Port of src/extensions/general/enable-banking/lib/__tests__/session-sharing.test.ts (11 cases):
fetchCrossCompanyAccountContext and unclaimedAccountsFor (api.open_banking.session_sharing, ported early by
banking.api.01/.03).

The TS queued one result per table and asserted the filters each chain applied; here the results are real rows of the
test user's companies, and a filter is shown by a row it must leave out (a revoked or never-activated connection, a
company the user is not a member of). The cash-accounts mock's normalizeIban is the real one. The context's `claims`
Map is a dict of ForeignIbanClaim.
"""

from uuid import UUID

import pytest
import pytest_asyncio
from api.models.user import User
from api.open_banking.session_sharing import ForeignIbanClaim, fetch_cross_company_account_context, unclaimed_accounts_for
from api.tests.banking.session_sharing_world import World, failing_reads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest_asyncio.fixture
async def w(session: AsyncSession, user: User) -> World:
  world = World(session, user)
  await world.company("company-1", "Aktiva AB", active=True)
  await world.company("company-2", "Sibling AB")
  return world


async def context(w: World):  # type: ignore[no-untyped-def]
  return await fetch_cross_company_account_context(w.session, w.user.id, UUID(w.ids["company-1"]), w.id("conn-active"))


@pytest.mark.asyncio
class TestFetchCrossCompanyAccountContext:
  async def test_claims_enabled_accounts_of_sibling_companies_remembers_deselections_resolves_names(self, w: World) -> None:
    await w.connection(
      "conn-sibling",
      "company-2",
      accounts=[{"uid": "a1", "iban": "SE11", "currency": "SEK", "enabled": True}, {"uid": "a2", "iban": "SE22", "currency": "SEK", "enabled": False}],
    )
    # The active company's own account never becomes a claim; its enabled accounts are its standing set and its
    # deselections are remembered.
    await w.connection(
      "conn-own-other-row",
      "company-1",
      accounts=[{"uid": "a3", "iban": "SE33", "currency": "SEK", "enabled": True}, {"uid": "a4", "iban": "SE44", "currency": "SEK", "enabled": False}],
    )
    ctx = await context(w)
    assert ctx is not None
    assert ctx.claims["SE11"] == ForeignIbanClaim(w.ids["company-2"], "Sibling AB")
    assert "SE33" not in ctx.claims
    assert ctx.active_company_ibans == {"SE33"}
    assert ctx.deselected_ibans == {"SE22", "SE44"}

  async def test_releases_the_accounts_of_an_archived_company_they_are_no_claim(self, w: World, session: AsyncSession) -> None:
    # So a company made anew can take them.
    await w.company("company-archived", "Gamla AB")
    await w.cash("company-archived", "SE55")
    await w.cash("company-2", "SE66")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": w.ids["company-archived"]})
    ctx = await context(w)
    assert ctx is not None
    assert "SE55" not in ctx.claims
    assert ctx.claims["SE66"] == ForeignIbanClaim(w.ids["company-2"], "Sibling AB")

  async def test_keeps_the_claim_when_the_claimant_lookup_fails(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails closed: the claim stands without a name.
    await w.cash("company-2", "SE55")
    with failing_reads(w.session, monkeypatch, "companies") as refused:
      ctx = await context(w)
    assert len(refused) == 1
    assert ctx is not None
    assert ctx.claims["SE55"] == ForeignIbanClaim(w.ids["company-2"], None)

  async def test_lets_the_active_companys_own_standing_state_outrank_a_sibling_claim(self, w: World) -> None:
    # The bank-list renewal case: the active company's cash_accounts row still books the IBAN.
    await w.connection("conn-sibling", "company-2", accounts=[{"uid": "a1", "iban": "SE11", "currency": "SEK", "enabled": True}])
    await w.cash("company-1", "SE11")
    ctx = await context(w)
    assert ctx is not None
    assert "SE11" not in ctx.claims
    assert "SE11" in ctx.active_company_ibans
    assert "SE11" not in ctx.deselected_ibans

  async def test_claims_ibans_held_by_sibling_companies_via_cash_accounts_too(self, w: World, session: AsyncSession) -> None:
    # The TS's companies lookup answered no row: a company without a name.
    await session.execute(text("UPDATE companies SET name = '' WHERE id = :c"), {"c": w.ids["company-2"]})
    await w.cash("company-2", "SE55")
    ctx = await context(w)
    assert ctx is not None
    assert ctx.claims["SE55"] == ForeignIbanClaim(w.ids["company-2"], None)

  async def test_lets_a_claim_outrank_a_remembered_deselection_for_the_same_iban(self, w: World) -> None:
    await w.connection("conn-a", "company-2", accounts=[{"uid": "a1", "iban": "SE11", "currency": "SEK", "enabled": True}])
    await w.connection("conn-b", "company-1", accounts=[{"uid": "a2", "iban": "SE11", "currency": "SEK", "enabled": False}])
    ctx = await context(w)
    assert ctx is not None
    assert "SE11" in ctx.claims
    assert "SE11" not in ctx.deselected_ibans

  async def test_treats_pending_selection_rows_asymmetrically_enabled_accounts_claim_disabled_flags_are_ignored(self, w: World) -> None:
    # An attach-created row is pending_selection with deliberately-offered enabled accounts and no cash rows until
    # its picker is saved: those claim. Its disabled flags are unconfirmed callback output and are not remembered.
    await w.connection(
      "conn-attached",
      "company-2",
      status="pending_selection",
      accounts=[{"uid": "a1", "iban": "SE11", "currency": "SEK", "enabled": True}, {"uid": "a2", "iban": "SE22", "currency": "SEK", "enabled": False}],
    )
    # The status filter (active, pending_selection, expired, error): a revoked row and a never-activated attempt
    # claim nothing.
    await w.connection("conn-revoked", "company-2", status="revoked", accounts=[{"uid": "a3", "iban": "SE77", "currency": "SEK", "enabled": True}])
    await w.connection("conn-pending", "company-2", status="pending", accounts=[{"uid": "a4", "iban": "SE88", "currency": "SEK", "enabled": True}])
    # 'expired' and 'error' rows still count.
    await w.connection("conn-expired", "company-2", status="expired", accounts=[{"uid": "a5", "iban": "SE99", "currency": "SEK", "enabled": True}])
    await w.connection("conn-error", "company-2", status="error", accounts=[{"uid": "a6", "iban": "SE98", "currency": "SEK", "enabled": True}])
    ctx = await context(w)
    assert ctx is not None
    assert "SE11" in ctx.claims
    assert "SE22" not in ctx.deselected_ibans
    assert set(ctx.claims) == {"SE11", "SE99", "SE98"}

  async def test_reads_cash_accounts_for_all_member_companies_active_included(self, w: World, other_user: User) -> None:
    await w.cash("company-1", "SE11")
    await w.cash("company-2", "SE22")
    # A company the user is not a member of books nothing for them.
    await w.company("company-3", "Främmande AB", owner=other_user)
    await w.cash("company-3", "SE33")
    ctx = await context(w)
    assert ctx is not None
    assert ctx.active_company_ibans == {"SE11"}
    assert set(ctx.claims) == {"SE22"}

  async def test_ignores_archived_companies_like_user_company_ids_does(self, w: World, session: AsyncSession) -> None:
    # A migration restart archives the old company and opens a new one for the same org number. The old company's bank
    # rows must neither claim nor deselect, else the new company's picker offers nothing (crm#1241).
    await w.company("company-archived", "Gamla AB")
    await w.connection(
      "conn-archived",
      "company-archived",
      status="expired",
      accounts=[{"uid": "a1", "iban": "SE11", "currency": "SEK", "enabled": True}, {"uid": "a2", "iban": "SE22", "currency": "SEK", "enabled": False}],
    )
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": w.ids["company-archived"]})
    ctx = await context(w)
    assert ctx is not None
    assert ctx.claims == {}
    assert ctx.deselected_ibans == set()

  async def test_returns_null_when_a_lookup_fails_so_the_caller_can_fail_closed(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    with failing_reads(w.session, monkeypatch, "bank_connections"):
      assert await context(w) is None


class TestUnclaimedAccountsFor:
  def test_strips_stale_claimed_by_and_deselected_flags_from_offered_accounts(self) -> None:
    accounts = [
      {
        "uid": "a1",
        "iban": "SE11",
        "currency": "SEK",
        "enabled": False,
        "ledger_account": "1938",
        "claimed_by_company_id": "company-9",
        "claimed_by_company_name": "Stale AB",
        "deselected_elsewhere": True,
      }
    ]
    offered = unclaimed_accounts_for(accounts, set())
    assert len(offered) == 1
    assert offered[0]["enabled"] is True
    for key in ("ledger_account", "claimed_by_company_id", "claimed_by_company_name", "deselected_elsewhere"):
      assert key not in offered[0]
