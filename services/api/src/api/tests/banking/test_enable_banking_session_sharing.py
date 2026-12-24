"""Port of src/extensions/general/enable-banking/__tests__/session-sharing.test.ts (21 cases, 26 rows): unclaimedAccountsFor,
findReusableSessions and fanOutSessionRenewal (api.open_banking.session_sharing).

The TS queued one result per `from(table)` and asserted the filters each chain applied; here the results are real
rows of the test user's companies, and each filter is shown by a row it must leave out. A failed lookup is a read of
that table the database refuses. The renew_shared_bank_connection RPC is replaced by a recorder, as the TS mocked
`rpc` (its own behavior is covered through the callback). PostgREST paged the sibling scan 1000 rows at a time; the
port reads it in one statement, so the paging case shows every sibling is read before the first renewal moves one
off the old session.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.cash_accounts.manage import CashAccountRpcError
from api.models.user import User
from api.open_banking import session_sharing
from api.open_banking.session_sharing import fan_out_session_renewal, find_reusable_sessions, unclaimed_accounts_for
from api.tests.banking.session_sharing_world import FUTURE, World, account, failing_reads
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class TestUnclaimedAccountsFor:
  def test_drops_accounts_whose_iban_a_cash_account_already_claims(self) -> None:
    accounts = [account(uid="a", iban="SE1111111111111111111111"), account(uid="b", iban="SE2222222222222222222222")]
    assert [a["uid"] for a in unclaimed_accounts_for(accounts, {"SE1111111111111111111111"})] == ["b"]

  def test_matches_claimed_ibans_regardless_of_spacing(self) -> None:
    accounts = [account(uid="a", iban="SE11 1111 1111 1111 1111 1111")]
    assert unclaimed_accounts_for(accounts, {"SE1111111111111111111111"}) == []

  def test_never_offers_an_account_without_an_iban(self) -> None:
    # Identity is the IBAN: without one nothing proves the account unclaimed.
    assert unclaimed_accounts_for([account(uid="a", iban=None)], set()) == []

  def test_offers_a_repeated_iban_only_once(self) -> None:
    # Some ASPSPs return one resource per balance type on the same account.
    accounts = [account(uid="a", iban="SE3333333333333333333333"), account(uid="b", iban="SE33 3333 3333 3333 3333 3333")]
    assert [a["uid"] for a in unclaimed_accounts_for(accounts, set())] == ["a"]

  def test_strips_the_source_company_ledger_mapping_and_enables_the_account(self) -> None:
    [result] = unclaimed_accounts_for([account(ledger_account="1942", enabled=False)], set())
    assert "ledger_account" not in result
    assert result["enabled"] is True


@pytest_asyncio.fixture
async def w(session: AsyncSession, user: User) -> World:
  world = World(session, user)
  await world.company("company-a", "Bolag A")
  await world.company("company-b", "Bolag B", active=True)
  return world


async def live_session(w: World, accounts: list[dict[str, Any]], label: str = "conn-a", company: str = "company-a", **columns: Any) -> str:
  return await w.connection(
    label,
    company,
    accounts=accounts,
    provider="testbanken-se",
    session_id=columns.pop("session_id", "sess-1"),
    psu_type="business",
    consent_expires=columns.pop("consent_expires", FUTURE),
    **columns,
  )


async def reusable(w: World, active: str = "company-b") -> list[dict[str, Any]]:
  return await find_reusable_sessions(w.session, w.user.id, UUID(w.ids[active]))


@pytest.mark.asyncio
class TestFindReusableSessions:
  async def test_returns_a_session_with_the_accounts_no_company_has_claimed(self, w: World) -> None:
    await live_session(w, [account(uid="claimed", iban="SE1111111111111111111111"), account(uid="free", iban="SE2222222222222222222222")])
    await w.cash("company-a", "SE1111111111111111111111")
    sessions = await reusable(w)
    assert len(sessions) == 1
    assert sessions[0]["companyName"] == "Bolag A"
    assert sessions[0]["sessionId"] == "sess-1"
    assert [a["uid"] for a in sessions[0]["availableAccounts"]] == ["free"]

  async def test_offers_nothing_when_every_account_is_already_claimed(self, w: World) -> None:
    await live_session(w, [account(uid="claimed", iban="SE1111111111111111111111")])
    await w.cash("company-a", "SE1111111111111111111111")
    assert await reusable(w) == []

  async def test_stops_offering_an_account_another_company_already_holds_but_has_not_mapped(self, w: World) -> None:
    # Between attaching a company and that company finishing its picker no cash_accounts row exists yet.
    await w.company("company-c", "Bolag C")
    await live_session(w, [account(uid="free", iban="SE2222222222222222222222")])
    # Carrier pass: company-b already took that account on attach.
    await w.connection("conn-b", "company-b", status="pending_selection", accounts=[account(iban="SE2222222222222222222222")])
    assert await reusable(w, "company-c") == []

  async def test_counts_only_enabled_cash_accounts_as_claimed(self, w: World) -> None:
    # The connect callback mirrors every account into cash_accounts, deselected ones included: a disabled mirror
    # holds nothing.
    await live_session(w, [account(uid="deselected", iban="SE2222222222222222222222", enabled=False)])
    await w.cash("company-a", "SE2222222222222222222222", enabled=False)
    sessions = await reusable(w)
    assert len(sessions) == 1
    assert [a["uid"] for a in sessions[0]["availableAccounts"]] == ["deselected"]

  async def test_scopes_the_query_to_the_user_other_companies_and_a_live_consent(self, w: World, other_user: User) -> None:
    free = [account(uid="free", iban="SE2222222222222222222222")]
    # The active company's own session, an expired consent, a lapsed consent and another user's session: none offered.
    await live_session(w, free, "conn-own", "company-b", session_id="sess-own")
    await live_session(w, [account(uid="x", iban="SE3333333333333333333333")], "conn-expired", status="expired", session_id="sess-expired")
    await live_session(
      w, [account(uid="y", iban="SE4444444444444444444444")], "conn-lapsed", session_id="sess-lapsed", consent_expires=datetime.now(UTC) - timedelta(days=1)
    )
    await w.company("company-x", "Främmande AB", owner=other_user)
    await live_session(w, [account(uid="z", iban="SE5555555555555555555555")], "conn-other", "company-x", session_id="sess-other", user=other_user)
    assert await reusable(w) == []

  async def test_offers_nothing_when_the_claimed_iban_lookup_fails(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fail closed, and never throw into the settings panel.
    await live_session(w, [account(uid="free", iban="SE2222222222222222222222")])
    with failing_reads(w.session, monkeypatch, "cash_accounts"):
      assert await reusable(w) == []

  async def test_returns_an_empty_list_when_the_session_lookup_fails(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await live_session(w, [account(uid="free", iban="SE2222222222222222222222")])
    with failing_reads(w.session, monkeypatch, "bank_connections"):
      assert await reusable(w) == []


@pytest.mark.asyncio
class TestTheAttachingCompanysOwnAccount:
  """One-session bank: company A's new login ended company B's session, and A's session now lists B's account (stored
  disabled, claimed by B). B still books that account on its own enabled cash account."""

  OWN_IBAN = "SE3333333333333333333333"

  async def _world(self, w: World, *, status: str | None) -> None:
    await live_session(
      w,
      [
        account(uid="a-own", iban="SE1111111111111111111111"),
        account(uid="b-own", iban=self.OWN_IBAN, enabled=False, claimed_by_company_id=w.ids["company-b"], claimed_by_company_name="Bolag B"),
      ],
      session_id="sess-a",
    )
    await w.cash("company-a", "SE1111111111111111111111", connection="conn-a")
    if status is None:
      await w.cash("company-b", self.OWN_IBAN)
    else:
      await w.connection("conn-b", "company-b", status=status, session_id=None if status == "revoked" else "sess-b")
      await w.cash("company-b", self.OWN_IBAN, connection="conn-b")

  @pytest.mark.parametrize("status", ["expired", "revoked", None])
  async def test_is_offered_back_when_no_live_connection_holds_it(self, w: World, status: str | None) -> None:
    await self._world(w, status=status)
    [offer] = await reusable(w)
    assert [a["uid"] for a in offer["availableAccounts"]] == ["b-own"]
    assert "claimed_by_company_id" not in offer["availableAccounts"][0]

  @pytest.mark.parametrize("status", ["active", "error", "pending_selection", "pending"])
  async def test_stays_claimed_while_a_connection_may_still_feed_it(self, w: World, status: str) -> None:
    await self._world(w, status=status)
    assert await reusable(w) == []

  async def test_stays_claimed_when_its_connection_cannot_be_read(self, w: World) -> None:
    await self._world(w, status="expired")
    # A binding whose connection row does not answer: the foreign key is what normally rules it out.
    await w.session.execute(text("SET LOCAL session_replication_role = replica"))
    await w.session.execute(text("UPDATE cash_accounts SET bank_connection_id = gen_random_uuid() WHERE iban = :i"), {"i": self.OWN_IBAN})
    await w.session.execute(text("SET LOCAL session_replication_role = origin"))
    assert await reusable(w) == []

  async def test_is_never_offered_to_a_third_company_while_the_owners_row_is_enabled(self, w: World) -> None:
    await self._world(w, status="expired")
    await w.company("company-c", "Bolag C")
    assert await reusable(w, "company-c") == []


@pytest.mark.asyncio
class TestOnlyEnableBankingSessionsAreShared:
  async def test_offers_no_open_payments_consent(self, w: World) -> None:
    await live_session(w, [account(uid="free", iban="SE2222222222222222222222")], aggregator="open_payments", bic="ESSESESS")
    assert await reusable(w) == []


class Renewals:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, w: World) -> None:
    self.calls: list[dict[str, Any]] = []
    self.answers: list[Any] = []
    self.on_call: Any = None

    async def renew(_session: Any, company_id: Any, connection_id: Any, source: Any, old: Any, new: Any, consent: Any, accounts: Any) -> Any:
      self.calls.append(
        {
          "p_company_id": w.label(str(company_id)),
          "p_connection_id": w.label(str(connection_id)),
          "p_source_connection_id": w.label(str(source)),
          "p_old_session_id": old,
          "p_new_session_id": new,
          "p_consent_expires": consent,
          "p_session_accounts": accounts,
        }
      )
      if self.on_call is not None:
        await self.on_call(_session)
      answer = self.answers.pop(0) if self.answers else {"applied": True, "remapped": 1, "unmatched": 0}
      if isinstance(answer, Exception):
        raise answer
      return answer

    monkeypatch.setattr(session_sharing, "renew_shared_bank_connection", renew)


@pytest.mark.asyncio
class TestFanOutSessionRenewal:
  @pytest.fixture
  def r(self, monkeypatch: pytest.MonkeyPatch, w: World) -> Renewals:
    return Renewals(monkeypatch, w)

  def input(self, w: World, **over: Any) -> dict[str, Any]:
    return {
      "oldSessionId": "sess-old",
      "newSessionId": "sess-new",
      "consentExpires": FUTURE.isoformat(),
      "excludeConnectionId": w.id("conn-a"),
      "sessionAccounts": [{"uid": "new-uid", "iban": "SE4444444444444444444444", "currency": "SEK"}],
      **over,
    }

  async def test_does_nothing_when_the_session_did_not_change(self, w: World, r: Renewals, monkeypatch: pytest.MonkeyPatch) -> None:
    with failing_reads(w.session, monkeypatch, "bank_connections") as reads:
      assert await fan_out_session_renewal(w.session, self.input(w, newSessionId="sess-old")) == {"movedCount": 0}
    assert reads == []
    assert r.calls == []

  async def test_commits_each_sibling_through_one_company_scoped_renewal_rpc(self, w: World, r: Renewals) -> None:
    await w.company("company-c", "Bolag C")
    await w.connection("conn-a", "company-a", session_id="sess-old")
    await w.connection("conn-b", "company-b", session_id="sess-old")
    await w.connection("conn-c", "company-c", session_id="sess-old")
    data = self.input(w)
    assert await fan_out_session_renewal(w.session, data) == {"movedCount": 2}
    assert len(r.calls) == 2
    for suffix in ("b", "c"):
      assert {
        "p_company_id": f"company-{suffix}",
        "p_connection_id": f"conn-{suffix}",
        "p_source_connection_id": "conn-a",
        "p_old_session_id": "sess-old",
        "p_new_session_id": "sess-new",
        "p_consent_expires": data["consentExpires"],
        "p_session_accounts": data["sessionAccounts"],
      } in r.calls

  async def test_counts_only_committed_renewals_and_continues_after_a_stale_or_failed_sibling(self, w: World, r: Renewals) -> None:
    await w.company("company-c", "Bolag C")
    await w.company("company-d", "Bolag D")
    for suffix in ("b", "c", "d"):
      await w.connection(f"conn-{suffix}", f"company-{suffix}", session_id="sess-old")
    r.answers = [CashAccountRpcError("Changed", "PT409"), {"applied": False, "reason": "connection-changed"}]
    assert await fan_out_session_renewal(w.session, self.input(w)) == {"movedCount": 1}
    assert len(r.calls) == 3

  async def test_does_not_write_after_a_failed_sibling_scan(self, w: World, r: Renewals, monkeypatch: pytest.MonkeyPatch) -> None:
    await w.connection("conn-b", "company-b", session_id="sess-old")
    with failing_reads(w.session, monkeypatch, "bank_connections"):
      assert await fan_out_session_renewal(w.session, self.input(w)) == {"movedCount": 0}
    assert r.calls == []

  async def test_reads_every_page_before_changing_the_session_used_by_the_scan_filter(self, w: World, r: Renewals) -> None:
    await w.session.execute(
      text("""INSERT INTO bank_connections (user_id, company_id, bank_name, status, session_id)
              SELECT :u, :c, 'Testbanken', 'active', 'sess-old' FROM generate_series(1, 1001)"""),
      {"u": w.user.id, "c": w.ids["company-b"]},
    )

    async def move_everyone(session: AsyncSession) -> None:
      # The first renewal moves every row off the old session: a scan still paging would miss the rest.
      await session.execute(text("UPDATE bank_connections SET session_id = 'sess-new' WHERE session_id = 'sess-old'"))

    r.on_call = move_everyone
    assert await fan_out_session_renewal(w.session, self.input(w)) == {"movedCount": 1001}
    assert len(r.calls) == 1001
