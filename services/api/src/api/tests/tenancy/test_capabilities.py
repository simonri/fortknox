"""Port of src/lib/entitlements/__tests__/has-capability.test.ts at the f55bc8614 pin (73 cases; 71 ported, 2 dropped).

The pin's new and changed cases (excludeTrial, readCapabilityAxes, the entitled/config-key report, the deleted-company
filter, the grants-read error log) hold behind_pin on src/lib/entitlements/has-capability.ts until the part of
tenancy.delta.07 that ports it; the collections connector key's cases hold behind_pin on keys.ts (tenancy.delta.08).

The per-table Supabase mock becomes rows in the test database (each company's creation-time trial grants are cleared
first, so a case sees exactly the grants it inserts). "Without touching the DB" is a session that fails the test on
any use. The cases that recorded the company_capability_grant_rows RPC parameters spy on the module-level function
(the spy delegates to the real one); the bulk source-filter cases spy on the bulk grants read. A table's `{error}`
is the read raising.

Dropped (Supabase plumbing that no longer exists, PLAN 6.1, as the multi-user and context ports did): 'falls back to
the direct read, team-scoped, when the RPC is missing (PGRST202)' for hasCapability and for getCompanyEntitlements:
the PGRST202 path, PostgREST's `.or()` scope filter and the teamId option that only fed it are gone. The two
'getCompanyEntitlements with teamId ...' cases keep their RPC-parameter assertions; their "no companies lookup"
half is moot.

The self-host block copy names Fortknox and FORTKNOX_CONNECTOR_KEY (DECISIONS.md tenancy.api.04).
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.companies import capabilities
from api.companies.capabilities import (
  CapabilityResolutionError,
  capability_blocked_response,
  get_company_entitlements,
  get_company_ids_with_capability,
  has_capability,
  require_capability,
)
from api.companies.entitlement_keys import CAPABILITY, CONNECTOR_CAPABILITIES, PAID_CAPABILITIES
from api.settings import Environment, settings
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOCAL_PAID = [k for k in PAID_CAPABILITIES if k not in CONNECTOR_CAPABILITIES]
HAS_CAPABILITY_AT_PIN = behind_pin("files", "src/lib/entitlements/has-capability.ts", "the capability resolver at the pin (tenancy.delta.07)")
KEYS_AT_PIN = behind_pin("files", "src/lib/entitlements/keys.ts", "collections as a connector key (tenancy.delta.08)")
CRED_VARS = (
  "ENABLE_BANKING_APP_ID",
  "ENABLE_BANKING_APP_ID_PRODUCTION",
  "ENABLE_BANKING_PRIVATE_KEY",
  "ENABLE_BANKING_PRIVATE_KEY_PRODUCTION",
  "SKATTEVERKET_OAUTH2_CLIENT_ID",
  "SKATTEVERKET_APIGW_CLIENT_ID",
  "QVALIA_API_KEY",
  "QVALIA_PARTNER_REG_NO",
)


def at(offset: timedelta) -> datetime:
  return datetime.now(UTC) + offset


MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


class Untouchable:
  """A session that fails the test when the code under test uses it (makeSupabase({}) with nothing configured)."""

  def __getattr__(self, name: str) -> Any:
    raise AssertionError(f"the database was touched ({name})")


NO_DB: Any = Untouchable()


@pytest.fixture(autouse=True)
def hosted(monkeypatch: pytest.MonkeyPatch) -> None:
  """Every case starts hosted, in the test environment, with no paywall flags and no own credentials."""
  monkeypatch.setattr(settings, "ENV", Environment.testing)
  for name in ("SELF_HOSTED", "FORCE_PAYWALL", "DISABLE_PAYWALL", *CRED_VARS):
    monkeypatch.setattr(settings, name, "")


def env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
  for name, value in values.items():
    if name == "ENV":
      monkeypatch.setattr(settings, "ENV", Environment(value))
    else:
      monkeypatch.setattr(settings, name, value)


async def bare_company(session: AsyncSession, *, team_id: UUID | None = None) -> UUID:
  """A company (and owner) with none of its creation-time trial grants left."""
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, team_id=team_id)
  await insert_company_member(session, company_id, user_id, "owner")
  await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
  return company_id


async def bare_team(session: AsyncSession) -> UUID:
  owner = await insert_user(session)
  team_id = uuid4()
  await session.execute(text("INSERT INTO teams (id, name, created_by) VALUES (:id, 'Firm', :u)"), {"id": team_id, "u": owner})
  await session.execute(text("DELETE FROM capability_grants WHERE team_id = :t"), {"t": team_id})
  return team_id


async def grant(
  session: AsyncSession,
  key: str,
  *,
  company_id: UUID | None = None,
  team_id: UUID | None = None,
  source: str = "manual",
  expires_at: datetime | None = None,
) -> None:
  await session.execute(
    text("INSERT INTO capability_grants (company_id, team_id, capability_key, source, expires_at) VALUES (:c, :t, :k, :s, :e)"),
    {"c": company_id, "t": team_id, "k": key, "s": source, "e": expires_at},
  )


async def disable(session: AsyncSession, company_id: UUID, key: str) -> None:
  await session.execute(text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, false)"), {"c": company_id, "k": key})


async def subscription(session: AsyncSession, company_id: UUID, status: str) -> None:
  await session.execute(text("INSERT INTO company_subscriptions (company_id, status) VALUES (:c, :s)"), {"c": company_id, "s": status})


GrantRowsCall = tuple[UUID, list[str], bool]


@pytest.fixture
def grant_rows_calls(monkeypatch: pytest.MonkeyPatch) -> list[GrantRowsCall]:
  """Records every company_capability_grant_rows call (the RPC parameters) and runs the real read."""
  calls: list[GrantRowsCall] = []
  real = capabilities.company_capability_grant_rows

  async def spy(session: AsyncSession, company_id: UUID, keys: list[str], connector_only: bool = False) -> Any:
    calls.append((company_id, list(keys), connector_only))
    return await real(session, company_id, keys, connector_only)

  monkeypatch.setattr(capabilities, "company_capability_grant_rows", spy)
  return calls


@pytest.fixture
def bulk_grant_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
  """Records which bulk grants reads ran (by scope column) and whether they carried the source=connector filter."""
  calls: list[tuple[str, bool]] = []
  real = capabilities._bulk_grant_scopes

  async def spy(session: AsyncSession, column: Any, ids: list[str], key: str, connector_only: bool) -> Any:
    calls.append((column, connector_only))
    return await real(session, column, ids, key, connector_only)

  monkeypatch.setattr(capabilities, "_bulk_grant_scopes", spy)
  return calls


def failing(monkeypatch: pytest.MonkeyPatch, target: Any, name: str) -> None:
  async def boom(*_args: Any, **_kwargs: Any) -> Any:
    raise OperationalError("SELECT", {}, Exception("boom"))

  monkeypatch.setattr(target, name, boom)


class TestHasCapability:
  async def test_returns_true_on_self_hosted_without_touching_the_db(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.ai) is True

  async def test_development_bypasses_the_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, ENV="development")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.ai) is True

  async def test_force_paywall_activates_the_real_gate_in_development(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, ENV="development", FORCE_PAYWALL="true")
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, expires_at=at(-MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.ai) is False

  async def test_force_paywall_never_overrides_self_hosted(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", FORCE_PAYWALL="true")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.ai) is True

  async def test_returns_true_for_an_unexpired_company_scoped_grant(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.ai) is True

  async def test_treats_a_null_expiry_as_never_expiring(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id)
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is True

  async def test_fails_closed_when_there_is_no_grant(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    assert await has_capability(session, company_id, CAPABILITY.ai) is False

  async def test_fails_closed_when_the_only_grant_is_expired(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, expires_at=at(-MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.ai) is False

  async def test_honours_a_firm_team_scoped_grant(self, session: AsyncSession) -> None:
    team_id = await bare_team(session)
    company_id = await bare_company(session, team_id=team_id)
    await grant(session, CAPABILITY.skatteverket, team_id=team_id, expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.skatteverket) is True

  async def test_returns_false_when_entitled_but_explicitly_disabled(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id)
    await disable(session, company_id, CAPABILITY.ai)
    assert await has_capability(session, company_id, CAPABILITY.ai) is False

  @HAS_CAPABILITY_AT_PIN
  async def test_fails_closed_when_the_grants_query_errors_and_logs_it(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
  ) -> None:
    # A grants read failure must reach error tracking (accounted#115).
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id)
    failing(monkeypatch, capabilities, "company_capability_grant_rows")
    assert await has_capability(session, company_id, CAPABILITY.ai) is False
    assert any("capability grants read failed; failing closed" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")

  @HAS_CAPABILITY_AT_PIN
  async def test_exclude_trial_the_seeded_trial_alone_does_not_entitle_a_paid_grant_beside_it_does(self, session: AsyncSession) -> None:
    trial_only = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=trial_only, source="trial", expires_at=at(MINUTE))
    assert await has_capability(session, trial_only, CAPABILITY.bank_sync) is True
    assert await has_capability(session, trial_only, CAPABILITY.bank_sync, exclude_trial=True) is False  # type: ignore[call-arg]

    # A card entered during the trial: Stripe keeps the subscription 'trialing' and writes a stripe grant next to it.
    carded = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=carded, source="trial", expires_at=at(MINUTE))
    await grant(session, CAPABILITY.bank_sync, company_id=carded, source="stripe")
    assert await has_capability(session, carded, CAPABILITY.bank_sync, exclude_trial=True) is True  # type: ignore[call-arg]

    for source in ("manual", "comp"):
      agreement = await bare_company(session)
      await grant(session, CAPABILITY.bank_sync, company_id=agreement, source=source)
      assert await has_capability(session, agreement, CAPABILITY.bank_sync, exclude_trial=True) is True  # type: ignore[call-arg]

    expired_paid = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=expired_paid, source="trial", expires_at=at(MINUTE))
    await grant(session, CAPABILITY.bank_sync, company_id=expired_paid, source="stripe", expires_at=at(-MINUTE))
    assert await has_capability(session, expired_paid, CAPABILITY.bank_sync, exclude_trial=True) is False  # type: ignore[call-arg]

  async def test_entitles_a_byra_client_through_the_team_grant(self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]) -> None:
    # The client company's user is a company member, never a team member: the team grant still entitles it.
    team_id = await bare_team(session)
    client_user = await insert_user(session)
    company_id = await insert_company(session, client_user, team_id=team_id)
    await insert_company_member(session, company_id, client_user, "owner")
    await session.execute(text("DELETE FROM capability_grants WHERE company_id = :c"), {"c": company_id})
    await grant(session, CAPABILITY.ai, team_id=team_id)
    async with as_user(session, client_user, company_id):
      assert await has_capability(session, company_id, CAPABILITY.ai) is True
    assert grant_rows_calls == [(company_id, [CAPABILITY.ai], False)]

  async def test_fails_closed_on_any_other_rpc_error(self, session: AsyncSession) -> None:
    # The RPC's 42501 for a signed-in non-member, with a grant that would otherwise entitle.
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id)
    outsider = await insert_user(session)
    async with as_user(session, outsider):
      assert await has_capability(session, company_id, CAPABILITY.ai) is False
      # The refusal ran in a savepoint: the transaction carries on.
      assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


class TestGetCompanyIdsWithCapability:
  async def test_resolves_direct_and_firm_grants_before_excluding_expired_and_disabled(self, session: AsyncSession) -> None:
    team_id = await bare_team(session)
    direct = await bare_company(session)
    firm = await bare_company(session, team_id=team_id)
    expired = await bare_company(session)
    disabled = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=direct)
    await grant(session, CAPABILITY.bank_sync, team_id=team_id, expires_at=at(MINUTE))
    await grant(session, CAPABILITY.bank_sync, company_id=expired, expires_at=at(-MINUTE))
    await grant(session, CAPABILITY.bank_sync, company_id=disabled)
    await disable(session, disabled, CAPABILITY.bank_sync)

    result = await get_company_ids_with_capability(session, [str(direct), str(firm), str(expired), str(disabled)], CAPABILITY.bank_sync)
    assert sorted(result) == sorted([str(direct), str(firm)])

  @HAS_CAPABILITY_AT_PIN
  async def test_exclude_trial_leaves_out_companies_covered_by_the_seeded_trial_alone(self, session: AsyncSession) -> None:
    team_id = await bare_team(session)
    direct = await bare_company(session)
    firm = await bare_company(session, team_id=team_id)
    trial_only = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=direct, source="trial", expires_at=at(MINUTE))
    await grant(session, CAPABILITY.bank_sync, company_id=direct, source="stripe")
    await grant(session, CAPABILITY.bank_sync, team_id=team_id)
    await grant(session, CAPABILITY.bank_sync, company_id=trial_only, source="trial", expires_at=at(MINUTE))
    ids = [str(direct), str(firm), str(trial_only)]
    assert sorted(await get_company_ids_with_capability(session, ids, CAPABILITY.bank_sync)) == sorted(ids)
    paid = await get_company_ids_with_capability(session, ids, CAPABILITY.bank_sync, exclude_trial=True)  # type: ignore[call-arg]
    assert sorted(paid) == sorted([str(direct), str(firm)])

  async def test_returns_every_valid_live_requested_company_when_the_paywall_is_bypassed(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    # A local capability: self-hosted is all-on, so only the live companies are read, never a grant or a config row.
    env(monkeypatch, SELF_HOSTED="true")
    company = str(await bare_company(session))
    assert await get_company_ids_with_capability(session, [company, company, "not-a-uuid"], CAPABILITY.ai) == {company}

  async def test_throws_on_a_database_error(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await bare_company(session)
    real_execute = session.execute

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "FROM companies" in str(statement):
        raise OperationalError("SELECT", {}, Exception("connection reset"))
      return await real_execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    with pytest.raises(CapabilityResolutionError, match="^Failed to resolve capability company scopes: .*connection reset"):
      await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.bank_sync)


class TestRequireCapability:
  async def test_returns_none_when_the_company_has_the_capability(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id)
    assert await require_capability(session, company_id, CAPABILITY.ai) is None

  async def test_returns_a_403_capability_blocked_response_when_missing(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    res = await require_capability(session, company_id, CAPABILITY.ai)
    assert res is not None
    assert res.status_code == 403
    body = json.loads(bytes(res.body))
    assert body["capability_blocked"] is True
    assert body["capability"] == CAPABILITY.ai


class TestGetCompanyEntitlements:
  async def test_reports_the_trial_expiry_while_the_trial_is_the_only_source(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    expiry = at(10 * DAY)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=expiry)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="trial", expires_at=expiry)
    result = await get_company_entitlements(session, company_id)
    assert result.trial_ends_at == expiry
    assert CAPABILITY.ai in result.capabilities
    assert CAPABILITY.bank_sync in result.capabilities
    assert result.entitlement_state == "trial"
    assert result.trial_expired_at is None
    assert result.to_wire()["trialEndsAt"] == expiry.isoformat()

  async def test_reads_grants_through_the_rpc_only(self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]) -> None:
    team_id = await bare_team(session)
    company_id = await bare_company(session, team_id=team_id)
    await grant(session, CAPABILITY.ai, team_id=team_id)
    result = await get_company_entitlements(session, company_id)
    assert CAPABILITY.ai in result.capabilities
    assert result.to_wire()["coverage"] == {"kind": "team", "coveredUntil": None}
    assert grant_rows_calls == [(company_id, list(PAID_CAPABILITIES), False)]

  async def test_hides_the_trial_once_a_non_trial_grant_is_active(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(10 * DAY))
    await grant(session, CAPABILITY.ai, company_id=company_id, source="stripe")
    result = await get_company_entitlements(session, company_id)
    assert result.trial_ends_at is None
    assert CAPABILITY.ai in result.capabilities
    assert result.entitlement_state == "paid"
    assert result.trial_expired_at is None

  async def test_reports_trial_expired_with_the_lapsed_expiry(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    expired_earlier = at(-2 * MINUTE)
    expired_latest = at(-MINUTE)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=expired_latest)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="trial", expires_at=expired_earlier)
    result = await get_company_entitlements(session, company_id)
    assert result.trial_ends_at is None
    assert result.capabilities == []
    assert result.entitlement_state == "trial_expired"
    assert result.trial_expired_at == expired_latest

  async def test_reports_lapsed_subscription_for_a_churned_payer(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(-MINUTE))
    await subscription(session, company_id, "canceled")
    result = await get_company_entitlements(session, company_id)
    assert result.entitlement_state == "lapsed_subscription"
    assert result.trial_ends_at is None
    assert result.capabilities == []

  async def test_a_live_subscription_status_never_marks_a_company_lapsed(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(-MINUTE))
    await subscription(session, company_id, "active")
    assert (await get_company_entitlements(session, company_id)).entitlement_state == "trial_expired"

  async def test_a_lone_comp_multi_user_grant_is_a_seat_not_the_paid_product(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(-MINUTE))
    await grant(session, CAPABILITY.multi_user, company_id=company_id, source="comp")
    result = await get_company_entitlements(session, company_id)
    assert result.entitlement_state == "trial_expired"
    assert result.coverage is None
    assert CAPABILITY.multi_user in result.capabilities

  async def test_covers_an_invoice_customer_by_agreement_with_the_grant_expiry(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    until = at(200 * DAY)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(-MINUTE))
    await grant(session, CAPABILITY.ai, company_id=company_id, source="manual", expires_at=until)
    result = await get_company_entitlements(session, company_id)
    assert result.entitlement_state == "paid"
    assert result.to_wire()["coverage"] == {"kind": "agreement", "coveredUntil": until.isoformat()}

  async def test_agreement_covered_until_is_the_earliest_dated_expiry(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    sooner, later, soonest = at(30 * DAY), at(300 * DAY), at(5 * DAY)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="comp", expires_at=later)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="comp", expires_at=sooner)
    await grant(session, CAPABILITY.skatteverket, company_id=company_id, source="comp")
    await grant(session, CAPABILITY.multi_user, company_id=company_id, source="comp", expires_at=soonest)
    result = await get_company_entitlements(session, company_id)
    assert result.to_wire()["coverage"] == {"kind": "agreement", "coveredUntil": sooner.isoformat()}

  async def test_an_all_open_ended_agreement_has_no_end_date(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="comp")
    assert (await get_company_entitlements(session, company_id)).to_wire()["coverage"] == {"kind": "agreement", "coveredUntil": None}

  async def test_an_expired_manual_grant_covers_nothing(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="manual", expires_at=at(-MINUTE))
    result = await get_company_entitlements(session, company_id)
    assert result.coverage is None
    assert result.entitlement_state != "paid"

  async def test_a_stripe_grant_wins_over_a_manual_grant(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="manual", expires_at=at(10 * DAY))
    await grant(session, CAPABILITY.ai, company_id=company_id, source="stripe", expires_at=at(20 * DAY))
    await subscription(session, company_id, "active")
    assert (await get_company_entitlements(session, company_id)).to_wire()["coverage"] == {"kind": "subscription", "coveredUntil": None}

  async def test_a_trialing_subscription_is_subscription_coverage_before_any_stripe_grant(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="trial", expires_at=at(10 * DAY))
    await subscription(session, company_id, "trialing")
    result = await get_company_entitlements(session, company_id)
    assert result.to_wire()["coverage"] == {"kind": "subscription", "coveredUntil": None}
    assert result.entitlement_state == "trial"

  async def test_a_team_scoped_grant_is_team_coverage_and_wins_over_a_company_agreement(self, session: AsyncSession) -> None:
    team_id = await bare_team(session)
    company_id = await bare_company(session, team_id=team_id)
    await grant(session, CAPABILITY.ai, team_id=team_id, source="manual")
    await grant(session, CAPABILITY.ai, company_id=company_id, source="comp", expires_at=at(10 * DAY))
    result = await get_company_entitlements(session, company_id)
    assert result.entitlement_state == "paid"
    assert result.to_wire()["coverage"] == {"kind": "team", "coveredUntil": None}

  async def test_reports_none_when_no_grant_rows_exist_at_all(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    result = await get_company_entitlements(session, company_id)
    assert result.entitlement_state == "none"
    assert result.trial_ends_at is None
    assert result.trial_expired_at is None
    assert result.capabilities == []

  async def test_self_hosted_holds_every_local_paid_capability_connector_keys_need_a_grant(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    env(monkeypatch, SELF_HOSTED="true")
    company_id = await bare_company(session)
    result = await get_company_entitlements(session, company_id)
    assert result.trial_ends_at is None
    assert result.capabilities == LOCAL_PAID
    assert result.entitlement_state == "none"

  async def test_dev_bypass_on_a_self_host_still_holds_everything(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", ENV="development")
    result = await get_company_entitlements(NO_DB, str(uuid4()))
    assert result.capabilities == list(PAID_CAPABILITIES)
    assert result.entitlement_state == "paid"


class TestCapabilityBlockedResponse:
  async def test_returns_a_bilingual_403_carrying_the_capability_key(self) -> None:
    res = capability_blocked_response(CAPABILITY.bank_sync)
    assert res.status_code == 403
    body = json.loads(bytes(res.body))
    assert body["error"]
    assert body["error_en"]
    assert body["capability_blocked"] is True
    assert body["capability"] == CAPABILITY.bank_sync


class TestSelfHostedConnectorCapabilities:
  @pytest.fixture(autouse=True)
  def self_hosted(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true")

  async def test_keeps_every_local_capability_all_on_without_touching_the_db(self) -> None:
    company = str(uuid4())
    for key in LOCAL_PAID:
      assert await has_capability(NO_DB, company, key) is True, key

  async def test_gates_a_connector_capability_on_a_grant(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="connector", expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is True

  async def test_fails_closed_for_a_connector_capability_without_a_grant_and_once_expired(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    assert await has_capability(session, company_id, CAPABILITY.skatteverket) is False
    await grant(session, CAPABILITY.org_lookup, company_id=company_id, source="connector", expires_at=at(-MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.org_lookup) is False

  async def test_keeps_the_dev_bypass_all_on_connector_capabilities_included(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, ENV="development")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.migration) is True

  async def test_force_paywall_runs_the_real_gate_for_connector_capabilities_but_never_for_local_ones(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    env(monkeypatch, ENV="development", FORCE_PAYWALL="true")
    company_id = await bare_company(session)
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is False
    assert await has_capability(session, company_id, CAPABILITY.ai) is True

  async def test_bulk_resolution_honours_the_same_partition(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    assert await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.ai) == {str(company_id)}
    assert await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.bank_sync) == set()

  async def test_entitlements_report_local_paid_keys_plus_active_connector_keys(self, session: AsyncSession) -> None:
    without_id = await bare_company(session)
    without = await get_company_entitlements(session, without_id)
    assert without.capabilities == LOCAL_PAID
    assert without.entitlement_state == "none"
    assert without.trial_ends_at is None
    assert without.trial_expired_at is None

    with_id = await bare_company(session)
    await grant(session, "bank_sync", company_id=with_id, source="connector", expires_at=at(MINUTE))
    with_grant = await get_company_entitlements(session, with_id)
    assert with_grant.capabilities == [k for k in PAID_CAPABILITIES if k in LOCAL_PAID or k == CAPABILITY.bank_sync]
    assert with_grant.entitlement_state == "paid"

  async def test_entitlements_narrow_the_grants_read_to_connector_keys_and_source_connector(
    self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    company_id = await bare_company(session)
    result = await get_company_entitlements(session, company_id)
    assert grant_rows_calls == [(company_id, [k for k in PAID_CAPABILITIES if k in CONNECTOR_CAPABILITIES], True)]
    assert result.capabilities == LOCAL_PAID
    assert result.entitlement_state == "none"

  async def test_entitlements_read_every_paid_key_and_every_source_on_hosted(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    env(monkeypatch, SELF_HOSTED="")
    team_id = await bare_team(session)
    company_id = await bare_company(session, team_id=team_id)
    await get_company_entitlements(session, company_id)
    assert grant_rows_calls == [(company_id, list(PAID_CAPABILITIES), False)]

  async def test_reads_only_source_connector_grants_so_the_trial_seed_cannot_unlock_a_connector(
    self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="trial", expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is False
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="connector", expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is True
    assert [c[2] for c in grant_rows_calls] == [True, True]

  async def test_bulk_resolution_applies_the_source_connector_filter_to_both_reads(
    self, session: AsyncSession, bulk_grant_reads: list[tuple[str, bool]]
  ) -> None:
    team_id = await bare_team(session)
    company_id = await bare_company(session, team_id=team_id)
    await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.skatteverket)
    assert bulk_grant_reads == [("company_id", True), ("team_id", True)]

  async def test_hosted_keeps_reading_grants_of_every_source(
    self,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    grant_rows_calls: list[GrantRowsCall],
    bulk_grant_reads: list[tuple[str, bool]],
  ) -> None:
    env(monkeypatch, SELF_HOSTED="")
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="trial", expires_at=at(MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is True
    assert [c[2] for c in grant_rows_calls] == [False]
    await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.bank_sync)
    assert [connector_only for _, connector_only in bulk_grant_reads] == [False]

  async def test_entitlements_ignore_trial_seeded_connector_rows(self, session: AsyncSession) -> None:
    seeded_id = await bare_company(session)
    await grant(session, "bank_sync", company_id=seeded_id, source="trial", expires_at=at(MINUTE))
    await grant(session, "skatteverket", company_id=seeded_id, source="trial", expires_at=at(MINUTE))
    seeded_only = await get_company_entitlements(session, seeded_id)
    assert seeded_only.capabilities == LOCAL_PAID
    assert seeded_only.entitlement_state == "none"
    assert seeded_only.trial_ends_at is None
    assert seeded_only.trial_expired_at is None

    mixed_id = await bare_company(session)
    await grant(session, "bank_sync", company_id=mixed_id, source="trial", expires_at=at(MINUTE))
    await grant(session, "skatteverket", company_id=mixed_id, source="connector", expires_at=at(MINUTE))
    mixed = await get_company_entitlements(session, mixed_id)
    assert mixed.capabilities == [k for k in PAID_CAPABILITIES if k in LOCAL_PAID or k == CAPABILITY.skatteverket]
    assert mixed.entitlement_state == "paid"


class TestSelfHostedOwnCredentialsSeam:
  async def test_own_eb_credentials_keep_bank_sync_all_on_without_touching_the_db(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", FORCE_PAYWALL="true", ENABLE_BANKING_APP_ID="own-app-id")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.bank_sync) is True
    # skatteverket has no own credentials here: still gated.
    company_id = await bare_company(session)
    assert await has_capability(session, company_id, CAPABILITY.skatteverket) is False

  async def test_own_skv_credentials_keep_skatteverket_all_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", SKATTEVERKET_APIGW_CLIENT_ID="own-client")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.skatteverket) is True
    env(monkeypatch, SKATTEVERKET_APIGW_CLIENT_ID="", SKATTEVERKET_OAUTH2_CLIENT_ID="own-oauth-client")
    assert await has_capability(NO_DB, str(uuid4()), CAPABILITY.skatteverket) is True

  async def test_own_credentials_never_unlock_org_lookup_or_migration(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", ENABLE_BANKING_APP_ID="own-app-id", SKATTEVERKET_APIGW_CLIENT_ID="own-client")
    company_id = await bare_company(session)
    assert await has_capability(session, company_id, CAPABILITY.org_lookup) is False
    assert await has_capability(session, company_id, CAPABILITY.migration) is False

  async def test_hosted_behaviour_is_unchanged_by_credential_settings(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, ENABLE_BANKING_APP_ID="hosted-always-has-these")
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, expires_at=at(-MINUTE))
    assert await has_capability(session, company_id, CAPABILITY.bank_sync) is False

  async def test_bulk_resolution_honours_the_seam(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    env(monkeypatch, SELF_HOSTED="true", ENABLE_BANKING_APP_ID="own-app-id")
    company_id = await bare_company(session)
    assert await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.bank_sync) == {str(company_id)}
    assert await get_company_ids_with_capability(session, [str(company_id)], CAPABILITY.skatteverket) == set()

  @KEYS_AT_PIN
  async def test_entitlements_count_own_credential_keys_as_local_paid_and_narrow_the_read(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    env(monkeypatch, SELF_HOSTED="true", ENABLE_BANKING_APP_ID="own-app-id")
    company_id = await bare_company(session)
    result = await get_company_entitlements(session, company_id)
    assert CAPABILITY.bank_sync in result.capabilities
    assert CAPABILITY.skatteverket not in result.capabilities
    assert result.entitlement_state == "none"
    # collections has no own-credentials form: it always needs a connector grant.
    assert [c[1] for c in grant_rows_calls] == [[CAPABILITY.skatteverket, CAPABILITY.collections]]  # type: ignore[attr-defined]

  @KEYS_AT_PIN
  async def test_entitlements_read_grants_only_for_collections_when_every_other_connector_upstream_has_own_credentials(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    env(monkeypatch, SELF_HOSTED="true", ENABLE_BANKING_APP_ID="own-app-id", SKATTEVERKET_APIGW_CLIENT_ID="own-client")
    company_id = await bare_company(session)
    result = await get_company_entitlements(session, company_id)
    # Collections runs only behind Connect, so even an instance with every own credential needs the connector grant.
    assert result.capabilities == [k for k in PAID_CAPABILITIES if k != "collections"]
    assert [c[1] for c in grant_rows_calls] == [["collections"]]

  async def test_self_host_block_copy_names_the_connector_key_hosted_copy_keeps_the_upsell(self, monkeypatch: pytest.MonkeyPatch) -> None:
    hosted = json.loads(bytes(capability_blocked_response(CAPABILITY.bank_sync).body))
    assert "prenumeration" in hosted["error"]
    env(monkeypatch, SELF_HOSTED="true")
    self_host = json.loads(bytes(capability_blocked_response(CAPABILITY.bank_sync).body))
    assert "FORTKNOX_CONNECTOR_KEY" in self_host["error"]
    assert "FORTKNOX_CONNECTOR_KEY" in self_host["error_en"]


class TestDeletedCompanyBulkResolution:
  """accounted#198: the bank-sync, Open Payments and skattekonto crons take get_company_ids_with_capability as their
  work list, so a deleted company (archived_at set) still covered by a grant kept being synced."""

  async def world(self, session: AsyncSession) -> tuple[list[str], list[str]]:
    byra = await bare_team(session)
    live = await bare_company(session)
    live_client = await bare_company(session, team_id=byra)
    deleted_own = await bare_company(session)
    deleted_trial = await bare_company(session)
    deleted_client = await bare_company(session, team_id=byra)
    await grant(session, CAPABILITY.bank_sync, company_id=live)
    await grant(session, CAPABILITY.bank_sync, company_id=deleted_own)
    await grant(session, CAPABILITY.bank_sync, company_id=deleted_trial, source="trial", expires_at=at(DAY))
    # A byrå agreement never expires and covers every client on the team.
    await grant(session, CAPABILITY.bank_sync, team_id=byra)
    for company_id in (deleted_own, deleted_trial, deleted_client):
      await session.execute(text("UPDATE companies SET archived_at = now() - interval '1 day' WHERE id = :c"), {"c": company_id})
    every = [str(c) for c in (live, live_client, deleted_own, deleted_trial, deleted_client)]
    return every, sorted([str(live), str(live_client)])

  @HAS_CAPABILITY_AT_PIN
  async def test_is_entitled_to_nothing_whether_its_own_grant_the_trial_or_a_byra_team_grant_covers_it(self, session: AsyncSession) -> None:
    every, live = await self.world(session)
    assert sorted(await get_company_ids_with_capability(session, every, CAPABILITY.bank_sync)) == live

  @HAS_CAPABILITY_AT_PIN
  async def test_is_entitled_to_nothing_when_the_paywall_is_bypassed_too(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    every, live = await self.world(session)
    env(monkeypatch, SELF_HOSTED="true")
    assert sorted(await get_company_ids_with_capability(session, every, CAPABILITY.ai)) == live


def axes_of(result: Any) -> dict[str, list[str]]:
  return {name: sorted(getattr(result, name)) for name in ("entitled", "disabled", "disabled_config_keys", "enabled_config_keys") if hasattr(result, name)}


async def config(session: AsyncSession, company_id: UUID, key: str, enabled: bool | None) -> None:
  await session.execute(
    text("INSERT INTO company_capability_config (company_id, capability_key, enabled) VALUES (:c, :k, coalesce(:e, false))"),
    {"c": company_id, "k": key, "e": enabled},
  )


AXES_KEYS = ["ai", "bank_sync", "skatteverket", "collections"]


class TestReadCapabilityAxes:
  """readCapabilityAxes: entitlement (grants) and enablement (company_capability_config) read apart, for many keys."""

  @HAS_CAPABILITY_AT_PIN
  async def test_keeps_entitlement_and_enablement_apart(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="stripe", expires_at=at(MINUTE))
    await grant(session, CAPABILITY.ai, company_id=company_id, source="comp")
    await grant(session, CAPABILITY.skatteverket, company_id=company_id, source="trial", expires_at=at(-MINUTE))
    await config(session, company_id, "ai", False)
    axes = await capabilities.read_capability_axes(session, company_id, AXES_KEYS)  # type: ignore[attr-defined]
    assert sorted(axes.entitled) == ["ai", "bank_sync"]
    assert list(axes.disabled) == ["ai"]

  @HAS_CAPABILITY_AT_PIN
  async def test_reads_every_key_in_one_grant_read(self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]) -> None:
    company_id = await bare_company(session)
    await capabilities.read_capability_axes(session, company_id, [*AXES_KEYS, "ai"])  # type: ignore[attr-defined]
    assert grant_rows_calls == [(company_id, AXES_KEYS, False)]

  @HAS_CAPABILITY_AT_PIN
  async def test_counts_a_row_as_turned_off_unless_it_says_enabled_and_reports_config_only_keys_apart(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await config(session, company_id, "ai", True)
    await config(session, company_id, "bank_sync", False)
    await config(session, company_id, "package:payroll", True)
    await config(session, company_id, "package:bank", False)
    axes = await capabilities.read_capability_axes(session, company_id, AXES_KEYS, config_keys=["package:payroll", "package:bank"])  # type: ignore[attr-defined]
    assert list(axes.disabled) == ["bank_sync"]
    assert list(axes.disabled_config_keys) == ["package:bank"]
    assert list(axes.enabled_config_keys) == ["package:payroll"]

  @HAS_CAPABILITY_AT_PIN
  @KEYS_AT_PIN
  async def test_on_a_self_host_holds_local_keys_outright_and_asks_only_for_connector_grants(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    env(monkeypatch, SELF_HOSTED="true")
    company_id = await bare_company(session)
    axes = await capabilities.read_capability_axes(session, company_id, AXES_KEYS)  # type: ignore[attr-defined]
    assert list(axes.entitled) == ["ai"]
    assert grant_rows_calls == [(company_id, ["bank_sync", "skatteverket", "collections"], True)]

  @HAS_CAPABILITY_AT_PIN
  async def test_raises_on_a_failed_grant_or_config_read(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    company_id = await bare_company(session)
    failing(monkeypatch, capabilities, "company_capability_grant_rows")
    with pytest.raises(Exception, match="capability grants"):
      await capabilities.read_capability_axes(session, company_id, AXES_KEYS)  # type: ignore[attr-defined]

  @HAS_CAPABILITY_AT_PIN
  async def test_reads_extra_config_only_keys_never_as_grants_and_reports_them_apart(
    self, session: AsyncSession, grant_rows_calls: list[GrantRowsCall]
  ) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="stripe")
    await config(session, company_id, "package:payroll", None)
    await config(session, company_id, "bank_sync", None)
    axes = await capabilities.read_capability_axes(session, company_id, AXES_KEYS, config_keys=["package:payroll", "package:bank"])  # type: ignore[attr-defined]
    assert grant_rows_calls == [(company_id, AXES_KEYS, False)]
    assert list(axes.disabled) == ["bank_sync"]
    assert list(axes.disabled_config_keys) == ["package:payroll"]

  @HAS_CAPABILITY_AT_PIN
  async def test_refuses_a_company_id_that_is_not_a_uuid_and_answers_an_empty_key_list_without_a_query(self) -> None:
    with pytest.raises(Exception, match="uuid"):
      await capabilities.read_capability_axes(NO_DB, "not-a-uuid", AXES_KEYS)  # type: ignore[attr-defined]
    axes = await capabilities.read_capability_axes(NO_DB, str(uuid4()), [])  # type: ignore[attr-defined]
    assert len(axes.entitled) + len(axes.disabled) == 0


class TestGetCompanyEntitlementsConfigKeys:
  @HAS_CAPABILITY_AT_PIN
  async def test_keeps_entitlement_before_enablement_and_every_turned_off_config_key(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="stripe")
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="stripe")
    await config(session, company_id, "bank_sync", False)
    await config(session, company_id, "package:assets", False)
    await subscription(session, company_id, "active")
    result: Any = await get_company_entitlements(session, company_id)
    assert result.capabilities == [CAPABILITY.ai]
    assert result.entitled_capabilities == [CAPABILITY.ai, CAPABILITY.bank_sync]
    assert result.disabled_config_keys == ["bank_sync", "package:assets"]
    assert result.enabled_config_keys == []

  @HAS_CAPABILITY_AT_PIN
  async def test_reads_every_config_row_subtracts_only_the_ones_turned_off_and_reports_the_ones_turned_on_apart(self, session: AsyncSession) -> None:
    company_id = await bare_company(session)
    await grant(session, CAPABILITY.ai, company_id=company_id, source="stripe")
    await grant(session, CAPABILITY.bank_sync, company_id=company_id, source="stripe")
    await config(session, company_id, "ai", True)
    await config(session, company_id, "bank_sync", False)
    await config(session, company_id, "package:payroll", True)
    await subscription(session, company_id, "active")
    result: Any = await get_company_entitlements(session, company_id)
    assert result.capabilities == [CAPABILITY.ai]
    assert result.disabled_config_keys == ["bank_sync"]
    assert result.enabled_config_keys == ["ai", "package:payroll"]

  @HAS_CAPABILITY_AT_PIN
  async def test_reports_no_turned_off_config_keys_when_nothing_is_entitled_and_every_paid_key_under_the_bypass(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    company_id = await bare_company(session)
    await config(session, company_id, "package:payroll", False)
    none: Any = await get_company_entitlements(session, company_id)
    assert none.entitled_capabilities == []
    assert none.disabled_config_keys == ["package:payroll"]
    env(monkeypatch, DISABLE_PAYWALL="true")
    bypassed: Any = await get_company_entitlements(NO_DB, str(uuid4()))
    assert bypassed.entitled_capabilities == list(PAID_CAPABILITIES)
    assert bypassed.disabled_config_keys == []


class TestCapabilityBlockedError:
  """Not in the TS suite: the pin's retryable/remediation fields and the raised form, on both deployments."""

  async def test_says_who_lifts_the_block_and_never_to_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
    hosted = capabilities.capability_blocked_error(CAPABILITY.bank_sync)
    assert hosted["retryable"] is False
    assert "Inställningar → Abonnemang (/settings/billing)" in hosted["remediation"]["description"]
    assert "bank_sync" in hosted["remediation"]["description"]
    env(monkeypatch, SELF_HOSTED="true")
    self_host = capabilities.capability_blocked_error(CAPABILITY.bank_sync)
    assert "FORTKNOX_CONNECTOR_KEY" in self_host["remediation"]["description"]

  async def test_the_refusal_carries_the_blocked_envelope_and_the_english_copy(self) -> None:
    refusal = capabilities.capability_blocked_refusal(CAPABILITY.ai)
    assert str(refusal) == capabilities.CAPABILITY_BLOCKED_MESSAGE_EN
    assert refusal.blocked == capabilities.capability_blocked_error(CAPABILITY.ai)
    assert (refusal.code, refusal.capability) == ("capability_blocked", CAPABILITY.ai)
