"""Port of src/lib/providers/__tests__/resolve-consent.test.ts. The rows are real: an update the TS mock answered with no
row is a pair another request has rotated in between."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.accounts.ops import DbResult
from api.common.execution_budget import ExecutionBudgetExceeded, current_execution_budget, with_execution_deadline
from api.common.fetch_with_timeout import FetchTimeoutError
from api.migration_providers import consent_resolution, consent_tokens, provider_oauth
from api.migration_providers.consent_resolution import resolve_consent
from api.migration_providers.consent_tokens import open_consent_token, seal_consent_token
from api.migration_providers.provider_errors import ConsentResolutionError, FortnoxOAuthError, ProviderCallError
from api.tests.import_export.arcim import Fake, insert_consent
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = datetime(2020, 1, 1, tzinfo=UTC)
NEW_PAIR = {"access_token": "new-access", "refresh_token": "new-refresh", "token_type": "Bearer", "expires_in": 3600}


def soon() -> datetime:
  return datetime.now(UTC) + timedelta(minutes=10)


def now_ms() -> float:
  return datetime.now(UTC).timestamp() * 1000


class Connections:
  """A company's provider connections, with every token endpoint replaced."""

  def __init__(self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company = session, company
    self.refreshes: dict[str, Fake] = {}
    for provider in ("fortnox", "visma", "briox", "wint", "bjorn_lunden"):
      self.refreshes[provider] = Fake(f"refresh_{provider}", [], NEW_PAIR)
      monkeypatch.setattr(provider_oauth, f"refresh_{provider}_token", self.refreshes[provider])

  async def connect(
    self,
    provider: str,
    *,
    status: int = 1,
    access: str = "old-access",
    refresh: str | None = "old-refresh",
    expires: datetime | None = PAST,
    account: str | None = "acct-1",
  ) -> str:
    consent = await insert_consent(self.session, self.company, provider=provider, status=status)
    await self.session.execute(
      text(
        """INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token, token_expires_at, provider_company_id)
           VALUES (:c, :p, :access, :refresh, :expires, :account)"""
      ),
      {"c": consent, "p": provider, "access": access, "refresh": refresh, "expires": expires, "account": account},
    )
    return consent

  async def stored(self, consent: str) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT * FROM provider_consent_tokens WHERE consent_id = :c"), {"c": consent})).mappings().one())

  async def pair(self, consent: str) -> tuple[str, str | None]:
    """The stored pair opened; both must be sealed."""
    row = await self.stored(consent)
    assert all(row[column] is None or row[column].startswith("pct1:") for column in ("access_token", "refresh_token"))
    return open_consent_token(row["access_token"]), row["refresh_token"] and open_consent_token(row["refresh_token"])

  async def revision(self, consent: str) -> str:
    return str((await self.stored(consent))["credential_revision"])

  def rotates_elsewhere(self, consent: str, answer: Any = NEW_PAIR, access: str = "winner-access") -> Callable[..., Any]:
    """A refresh during which another request stores its own pair."""

    async def refresh(*_args: Any) -> Any:
      await self.session.execute(
        text("UPDATE provider_consent_tokens SET access_token = :a, refresh_token = :r, token_expires_at = :e WHERE consent_id = :c"),
        {"a": seal_consent_token(access), "r": seal_consent_token("winner-refresh"), "e": soon(), "c": consent},
      )
      if isinstance(answer, Exception):
        raise answer
      return answer

    return refresh

  async def resolve(self, consent: str, rejected: str | None = None) -> consent_resolution.ResolvedConsent:
    return await resolve_consent(self.session, str(self.company), consent, rejected_access_token=rejected)


@pytest_asyncio.fixture
async def connections(session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch) -> Connections:
  monkeypatch.setenv("PERSONNUMMER_ENCRYPTION_KEY", "test-personnummer-key")
  return Connections(session, company, monkeypatch)


class TestWhatIsNoConnection:
  async def test_answers_404_for_an_unknown_consent_and_for_another_companys(self, connections: Connections) -> None:
    consent = await connections.connect("briox", expires=soon())
    for company, asked in ((connections.company, str(uuid4())), (connections.company, "no-uuid"), (uuid4(), consent)):
      with pytest.raises(ConsentResolutionError, match="Consent not found") as refused:
        await resolve_consent(connections.session, str(company), asked)
      assert refused.value.status == 404

  async def test_refuses_a_revoked_consent_and_one_without_tokens(self, connections: Connections) -> None:
    revoked = await connections.connect("briox", status=2)
    with pytest.raises(ConsentResolutionError, match="not in a valid status") as refused:
      await connections.resolve(revoked)
    assert refused.value.status == 403
    empty = await insert_consent(connections.session, connections.company, provider="briox", status=0)
    with pytest.raises(ConsentResolutionError, match="No tokens found") as missing:
      await connections.resolve(empty)
    assert missing.value.status == 401


class TestTheBudget:
  async def test_defers_without_rotating_when_the_refresh_and_the_write_cannot_fit(self, connections: Connections) -> None:
    consent = await connections.connect("briox")
    with pytest.raises(ExecutionBudgetExceeded):
      await with_execution_deadline(now_ms() + 14_000, "credentials", lambda: connections.resolve(consent))
    assert connections.refreshes["briox"].calls == []
    assert (await connections.stored(consent))["access_token"] == "old-access"

  async def test_leaves_the_write_the_last_five_seconds_of_the_callers_budget(self, connections: Connections) -> None:
    consent = await connections.connect("briox")
    deadline = now_ms() + 20_000
    seen: list[float] = []

    def refresh(*_args: Any) -> Any:
      budget = current_execution_budget()
      assert budget is not None
      seen.append(budget.deadline)
      return NEW_PAIR

    connections.refreshes["briox"].answer = refresh
    result = await with_execution_deadline(deadline, "credentials", lambda: connections.resolve(consent))
    assert (result["accessToken"], seen) == ("new-access", [deadline - 5_000])
    assert await connections.pair(consent) == ("new-access", "new-refresh")

  async def test_does_not_turn_a_slow_refresh_into_expired_credentials(self, connections: Connections) -> None:
    consent = await connections.connect("briox")
    connections.refreshes["briox"].answer = timeout = FetchTimeoutError("refresh timed out")
    with pytest.raises(FetchTimeoutError) as raised:
      await with_execution_deadline(now_ms() + 20_000, "credentials", lambda: connections.resolve(consent))
    assert raised.value is timeout


class TestATokenTheProviderRefused:
  """Stamped valid for ten more minutes: our clock says alive, Fortnox said 401."""

  async def test_refreshes_the_refused_token_although_its_expiry_has_not_passed(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox", expires=soon())
    result = await connections.resolve(consent, "old-access")
    assert (result["accessToken"], result.get("credentialRevision")) == ("new-access", await connections.revision(consent))
    assert len(connections.refreshes["fortnox"].calls) == 1

  async def test_serves_a_token_another_request_rotated_since(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox", access="rotated-elsewhere", expires=soon())
    assert (await connections.resolve(consent, "old-access"))["accessToken"] == "rotated-elsewhere"
    assert connections.refreshes["fortnox"].calls == []

  async def test_answers_a_gone_refresh_grant_with_auth_expired(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox", expires=soon())
    connections.refreshes["fortnox"].answer = FortnoxOAuthError("refresh", 400, "invalid_grant")
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent, "old-access")
    assert (refused.value.code, refused.value.provider_code) == ("PROVIDER_AUTH_EXPIRED", "invalid_grant")

  async def test_leaves_a_live_token_alone_when_no_refusal_is_named(self, connections: Connections) -> None:
    for provider in ("fortnox", "briox"):
      consent = await connections.connect(provider, expires=soon())
      result = await connections.resolve(consent)
      assert (result["accessToken"], result.get("providerCompanyId"), result["consent"]["id"]) == ("old-access", "acct-1", consent)
      assert connections.refreshes[provider].calls == []


class TestTheRotatedPair:
  @pytest.mark.parametrize("provider", ["visma", "fortnox"])
  async def test_keeps_the_stored_refresh_token_when_the_answer_has_none(self, connections: Connections, provider: str) -> None:
    consent = await connections.connect(provider)
    connections.refreshes[provider].answer = {"access_token": "new-access", "token_type": "Bearer", "expires_in": 3600}
    assert (await connections.resolve(consent))["accessToken"] == "new-access"
    row = await connections.stored(consent)
    assert (open_consent_token(row["access_token"]), open_consent_token(row["refresh_token"])) == ("new-access", "old-refresh")
    assert row["token_expires_at"] > datetime.now(UTC)

  async def test_is_stored_and_committed_when_the_guarded_update_wins(self, connections: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    """The provider has retired the old pair: a failure of the caller must not roll the new one back."""
    consent = await connections.connect("briox")
    commits: list[tuple[str, str | None]] = []
    commit = connections.session.commit

    async def spied() -> None:
      commits.append(await connections.pair(consent))
      await commit()

    monkeypatch.setattr(connections.session, "commit", spied)
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("credentialRevision")) == ("new-access", None)
    assert connections.refreshes["briox"].args == [("old-refresh", "old-access")]
    assert commits == [("new-access", "new-refresh")]
    assert (await connections.stored(consent))["token_expires_at"] > datetime.now(UTC) + timedelta(minutes=59)

  @pytest.mark.parametrize("provider", ["briox", "fortnox"])
  async def test_gives_way_to_the_pair_a_concurrent_refresh_stored(self, connections: Connections, provider: str) -> None:
    """Refreshing again would retire the winner's pair."""
    consent = await connections.connect(provider)
    connections.refreshes[provider].answer = connections.rotates_elsewhere(consent)
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("providerCompanyId")) == ("winner-access", "acct-1")
    assert len(connections.refreshes[provider].calls) == 1
    assert await connections.pair(consent) == ("winner-access", "winner-refresh")

  async def test_serves_its_own_pair_when_the_connection_was_removed_meanwhile(self, connections: Connections) -> None:
    consent = await connections.connect("briox")

    async def refresh(*_args: Any) -> Any:
      await connections.session.execute(text("DELETE FROM provider_consent_tokens WHERE consent_id = :c"), {"c": consent})
      return NEW_PAIR

    connections.refreshes["briox"].answer = refresh
    assert (await connections.resolve(consent))["accessToken"] == "new-access"

  async def test_fails_loudly_when_it_cannot_be_stored(self, connections: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    consent = await connections.connect("briox")
    refused = DbResult([], DBAPIError("UPDATE", {}, Exception("connection reset")))
    monkeypatch.setattr(consent_resolution, "update_consent_tokens", Fake("update", [], refused))
    with pytest.raises(ConsentResolutionError, match="re-enter the credentials") as failure:
      await connections.resolve(consent)
    assert failure.value.status == 500

  async def test_names_the_revision_of_the_saved_fortnox_token_not_of_the_expired_one(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox")
    before = await connections.revision(consent)
    revision = (await connections.resolve(consent)).get("credentialRevision")
    assert revision == await connections.revision(consent) != before

  async def test_refreshes_wint_with_the_refresh_token_alone(self, connections: Connections) -> None:
    consent = await connections.connect("wint", account="4711")
    result = await connections.resolve(consent)
    assert connections.refreshes["wint"].args == [("old-refresh",)]
    assert (result["accessToken"], result.get("providerCompanyId")) == ("new-access", "4711")
    assert await connections.pair(consent) == ("new-access", "new-refresh")

  async def test_renews_our_own_token_for_björn_lundén_which_has_no_refresh_token(self, connections: Connections) -> None:
    consent = await connections.connect("bjornlunden", refresh=None, account="user-key")
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("providerCompanyId")) == ("new-access", "user-key")
    assert await connections.pair(consent) == ("new-access", None)


class TestARefusedRefresh:
  @pytest.mark.parametrize(
    ("provider", "failure"),
    [
      ("briox", 'Briox token refresh failed: 400 {"error":"invalid_grant"}'),
      ("wint", "WINT token refresh failed: 401"),
      ("visma", "Visma refused: 400"),
    ],
  )
  async def test_asks_for_a_reconnect(self, connections: Connections, provider: str, failure: str) -> None:
    """The token helpers raise plain errors whose status is only in the text."""
    consent = await connections.connect(provider)
    connections.refreshes[provider].answer = RuntimeError(failure)
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent)
    assert (refused.value.code, refused.value.provider) == ("PROVIDER_AUTH_EXPIRED", provider)

  @pytest.mark.parametrize(
    ("provider", "failure"),
    [("fortnox", FortnoxOAuthError("refresh", 401, "error_missing_license")), ("visma", RuntimeError("Visma refresh failed: error_missing_license"))],
  )
  async def test_names_a_missing_licence_which_no_reconnect_cures(self, connections: Connections, provider: str, failure: Exception) -> None:
    consent = await connections.connect(provider)
    connections.refreshes[provider].answer = failure
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent)
    assert (refused.value.code, refused.value.provider) == ("PROVIDER_LICENSE_MISSING", provider)

  @pytest.mark.parametrize(
    ("failure", "code"),
    [
      (FortnoxOAuthError("refresh", 429, "rate_limited", 7200), "PROVIDER_RATE_LIMITED"),
      (FortnoxOAuthError("refresh", 503), "PROVIDER_UPSTREAM_ERROR"),
      (FortnoxOAuthError("refresh", 401, "invalid_client"), "PROVIDER_CONFIGURATION_ERROR"),
      (httpx.ConnectError("fetch failed"), "PROVIDER_UNREACHABLE"),
      (RuntimeError("unexpected response"), "PROVIDER_UPSTREAM_ERROR"),
    ],
  )
  async def test_does_not_turn_a_temporary_or_operator_failure_into_expired_authorization(
    self, connections: Connections, failure: Exception, code: str
  ) -> None:
    consent = await connections.connect("fortnox")
    revision = await connections.revision(consent)
    connections.refreshes["fortnox"].answer = failure
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent)
    assert (refused.value.code, refused.value.credential_revision) == (code, revision)
    assert refused.value.retry_after_seconds == getattr(failure, "retry_after_seconds", None)
    assert (await connections.stored(consent))["access_token"] == "old-access"

  async def test_adopts_credentials_renewed_during_a_losing_invalid_grant(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox")
    lost = connections.rotates_elsewhere(consent, FortnoxOAuthError("refresh", 400, "invalid_grant"), "renewed")
    connections.refreshes["fortnox"].answer = lost
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("credentialRevision")) == ("renewed", await connections.revision(consent))
    assert len(connections.refreshes["fortnox"].calls) == 1

  async def test_requires_a_reconnect_when_there_is_no_refresh_token(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox", refresh=None)
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent)
    found = refused.value
    assert (found.code, found.provider_code) == ("PROVIDER_AUTH_EXPIRED", "refresh_token_missing")
    assert found.credential_revision == await connections.revision(consent)
    other = await connections.connect("visma", refresh=None)
    with pytest.raises(ConsentResolutionError, match="no refresh token available") as unusable:
      await connections.resolve(other)
    assert unusable.value.status == 401
    assert connections.refreshes["fortnox"].calls == connections.refreshes["visma"].calls == []

  async def test_keeps_the_evidence_when_the_row_cannot_be_read_again(self, connections: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    consent = await connections.connect("fortnox")
    revision = await connections.revision(consent)
    read = await consent_tokens.read_consent_tokens(connections.session, consent)
    unreadable = consent_tokens.ConsentTokensRead(None, False, RuntimeError("connection reset"))
    reads = Fake("read", [], unreadable)
    reads.once = [read]
    monkeypatch.setattr(consent_resolution, "read_consent_tokens", reads)
    connections.refreshes["fortnox"].answer = FortnoxOAuthError("refresh", 400, "invalid_grant")
    with pytest.raises(ProviderCallError) as refused:
      await connections.resolve(consent)
    found = refused.value
    assert (found.code, found.provider_code, found.credential_revision, found.status) == ("PROVIDER_AUTH_EXPIRED", "invalid_grant", revision, 400)


class TestSealedStorage:
  async def test_opens_a_sealed_row_and_serves_it_without_writing(self, connections: Connections) -> None:
    consent = await connections.connect("briox", access=seal_consent_token("old-access"), refresh=seal_consent_token("old-refresh"), expires=soon())
    before = await connections.stored(consent)
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("credentialRevision")) == ("old-access", str(before["credential_revision"]))
    assert await connections.stored(consent) == before

  async def test_reseals_a_plaintext_row_it_serves_and_hands_out_the_new_revision(self, connections: Connections) -> None:
    consent = await connections.connect("briox", expires=soon())
    before = await connections.revision(consent)
    result = await connections.resolve(consent)
    assert await connections.pair(consent) == ("old-access", "old-refresh")
    assert (result["accessToken"], result.get("credentialRevision")) == ("old-access", await connections.revision(consent))
    assert result.get("credentialRevision") != before
    assert connections.refreshes["briox"].calls == []

  async def test_still_serves_a_plaintext_row_when_the_reseal_fails(self, connections: Connections, monkeypatch: pytest.MonkeyPatch) -> None:
    consent = await connections.connect("briox", expires=soon())
    refused = DbResult([], DBAPIError("UPDATE", {}, Exception("connection reset")))
    monkeypatch.setattr(consent_tokens, "update_consent_tokens", Fake("update", [], refused))
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("credentialRevision")) == ("old-access", await connections.revision(consent))

  async def test_reseals_a_bokio_token_which_no_refresh_ever_rewrites(self, connections: Connections) -> None:
    consent = await connections.connect("bokio", access="bokio-token", refresh=None, expires=None, account="guid")
    result = await connections.resolve(consent)
    assert (result["accessToken"], result.get("providerCompanyId")) == ("bokio-token", "guid")
    assert await connections.pair(consent) == ("bokio-token", None)

  async def test_opens_a_sealed_pair_for_the_refresh_and_seals_the_rotated_one(self, connections: Connections) -> None:
    consent = await connections.connect("fortnox", access=seal_consent_token("old-access"), refresh=seal_consent_token("old-refresh"))
    assert (await connections.resolve(consent))["accessToken"] == "new-access"
    [(_, refresh_token)] = connections.refreshes["fortnox"].args
    assert refresh_token == "old-refresh"
    assert await connections.pair(consent) == ("new-access", "new-refresh")
