"""Ports of src/lib/notices/__tests__/categories.test.ts (71 cases) and aggregate.test.ts (13), on real rows. What only pages ask
(skvConnectionState, skvAuthErrorNeedsReconnect) and the messages in both languages are apps/web/src/lib/notices/predicates.test.ts.

Accounted handed the Skatteverket detector a service-role client, since end users could not read the token columns; here one
session reads every row, and the detector names the caller's own."""

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent import repository
from api.agent.notices import aggregate, categories
from api.agent.notices.aggregate import get_company_notices
from api.agent.notices.predicates import expiring_bank_connections_from, skv_status_needs_reconnect
from api.agent.notices.types import NOTICE_CATEGORIES, NOTICE_PRIORITY, Notice
from api.companies import other_account_hint
from api.integrations import skatteverket
from api.settings import settings
from api.tests.agent.conftest import Calls, colleague, insert_row, scalars, second_company
from api.tests.fixtures.pg import Seeded
from api.transactions import bank_feed_switch_campaign
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 8, 19, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)
DEADLINE_PARAM = 1794225600000  # Date.parse('2026-11-09T12:00:00Z')


@pytest.fixture(autouse=True)
def enabled_integrations(monkeypatch: pytest.MonkeyPatch) -> None:
  """categories.test.ts pins the enabled set, so its cases also pass in the core-only build."""
  monkeypatch.setattr(settings, "INTEGRATIONS_ENABLED", "cloud-backup,skatteverket")


type Detector = Callable[[AsyncSession, Seeded], Awaitable[Any]]

DETECTORS: dict[str, Detector] = {
  "no_fiscal_year": lambda s, t: categories.detect_no_fiscal_year(s, t.company_id),
  "broken": lambda s, t: categories.detect_broken_bank_connections(s, t.company_id),
  "expiring": lambda s, t: categories.detect_expiring_bank_connections(s, t.company_id, NOW),
  "skv_disconnected": lambda s, t: categories.detect_skv_disconnected(s, t.user_id, t.company_id, NOW),
  "pos": lambda s, t: categories.detect_pos_connection_action(s, t.company_id),
  "backup": lambda s, t: categories.detect_backup_failing(s, t.company_id),
  "skv_unexplained": lambda s, t: categories.detect_skv_unexplained(s, t.company_id),
  "other_account": lambda s, t: categories.detect_other_account_hint(s, t.company_id, t.user_id),
}


def digest(*parts: str) -> str:
  return f"{len(parts)}@{hashlib.sha256(','.join(sorted(parts)).encode()).hexdigest()[:8]}"


async def bank(session: AsyncSession, tenant: Seeded, status: str, bank_name: str | None = "SEB", **columns: Any) -> str:
  return await insert_row(
    session, "bank_connections", **{"company_id": tenant.company_id, "user_id": tenant.user_id, "bank_name": bank_name, "status": status, **columns}
  )


class TestExpiringBankConnectionsFrom:
  @pytest.mark.parametrize(
    ("left", "days"),
    [
      (14 * DAY, 14),
      (15 * DAY, None),
      # Already expired is broken, not expiring.
      (-DAY, None),
      (timedelta(0), None),
      (None, None),
      # A started day counts whole.
      (timedelta(hours=1), 1),
      (14 * DAY + timedelta(microseconds=900), 14),
    ],
  )
  def test_counts_the_days_left(self, left: timedelta | None, days: int | None) -> None:
    row = {"id": "c1", "bank_name": "SEB", "consent_expires": None if left is None else NOW + left}
    assert expiring_bank_connections_from([row], NOW) == ([{"id": "c1", "bank_name": "SEB", "days_left": days}] if days else [])


@pytest.mark.parametrize(
  ("status", "reconnect"),
  [
    ({"connected": True, "needs_reconsent": True}, True),
    ({"connected": True, "expired": True, "can_refresh": False}, True),
    ({"connected": True, "expired": True, "can_refresh": True}, False),
    ({"connected": False, "needs_reconsent": True}, False),
    ({"connected": True, "disabled": True, "needs_reconsent": True}, False),
    ({"connected": True, "ombud": True, "needs_reconsent": True}, False),
    ({"connected": True, "ombud": True, "expired": True, "can_refresh": False}, False),
  ],
)
def test_skv_status_needs_reconnect(status: dict[str, bool], reconnect: bool) -> None:
  assert skv_status_needs_reconnect(**status) is reconnect


def switch_state(**overrides: Any) -> dict[str, Any]:
  return {
    "state": "pending",
    "pending": [{"connection_id": "c1", "bank_name": "Swedbank"}],
    "uncovered": [],
    "open_payments": 0,
    "deadline": "2026-11-09",
    "days_left": 20,
    "passed": False,
    "urgent": False,
    **overrides,
  }


WISE = {"connection_id": "c9", "bank_name": "Wise"}
PAYPAL = {"connection_id": "b", "bank_name": "PayPal"}


class TestBankSwitchNotices:
  @pytest.fixture
  def campaign(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    calls = Calls(switch_state())
    monkeypatch.setattr(bank_feed_switch_campaign, "switch_state_for", calls)
    return calls

  @pytest.mark.asyncio
  async def test_stay_quiet_while_the_campaign_does_not_apply(self, session: AsyncSession, campaign: Calls) -> None:
    campaign.result = None
    company_id = uuid4()
    assert await categories.detect_bank_switch_needed(session, company_id, NOW) is None
    assert await categories.detect_bank_switch_uncovered(session, company_id, NOW) is None
    assert await categories.detect_bank_switch_notices(session, company_id, NOW) == []
    assert campaign.seen[0] == ((session, company_id), {"now": NOW})

  @pytest.mark.asyncio
  async def test_the_one_connection_links_straight_into_the_switch(self, session: AsyncSession, campaign: Calls) -> None:
    assert await categories.detect_bank_switch_needed(session, uuid4(), NOW) == {
      "id": "bank_switch_needed:c1=2026-11-09",
      "category": "bank_switch_needed",
      "severity": "warning",
      "messageKey": "bank_switch_update_one",
      "messageParams": {"bank": "Swedbank", "deadline": DEADLINE_PARAM},
      "actionKey": "bank_switch_here",
      "actionHref": "/settings/connections?bank_connect_switch=c1",
    }
    unnamed = categories.bank_switch_needed_notice(switch_state(pending=[{"connection_id": "c1", "bank_name": ""}]))
    assert unnamed is not None
    assert (unnamed["messageKey"], unnamed["messageParams"]) == ("bank_switch_update_one", {"deadline": DEADLINE_PARAM})

  def test_several_are_one_counted_notice_with_a_bounded_id(self) -> None:
    pending = [{"connection_id": "c2", "bank_name": "SEB"}, {"connection_id": "c1", "bank_name": "Swedbank"}]
    notice = categories.bank_switch_needed_notice(switch_state(pending=pending))
    assert notice is not None
    assert notice["id"] == f"bank_switch_needed:{digest('c1=2026-11-09', 'c2=2026-11-09')}"
    assert (notice["messageKey"], notice["messageParams"]) == ("bank_switch_update_many", {"count": 2, "deadline": DEADLINE_PARAM})
    assert (notice["actionKey"], notice["actionHref"]) == ("bank_switch_here", "/settings/connections")
    stopped = categories.bank_switch_needed_notice(switch_state(pending=pending, passed=True))
    assert stopped is not None
    assert stopped["messageKey"] == "bank_switch_stopped_many"

  def test_past_the_deadline_it_reads_as_broken_under_an_id_of_its_own(self) -> None:
    notice = categories.bank_switch_needed_notice(switch_state(passed=True, days_left=-1, urgent=True))
    assert notice == {
      "id": "bank_switch_needed:c1=2026-11-09:stopped",
      "category": "bank_switch_needed",
      "severity": "error",
      "messageKey": "bank_switch_stopped_one",
      "messageParams": {"bank": "Swedbank", "deadline": DEADLINE_PARAM},
      "actionKey": "bank_switch_action",
      "actionHref": "/settings/connections?bank_connect_switch=c1",
    }
    unnamed = categories.bank_switch_needed_notice(switch_state(passed=True, pending=[{"connection_id": "c1", "bank_name": ""}]))
    assert unnamed is not None
    assert unnamed["messageKey"] == "bank_switch_stopped_one_unnamed"
    assert categories.bank_switch_needed_notice(switch_state(pending=[])) is None

  @pytest.mark.asyncio
  async def test_banks_the_new_provider_does_not_reach_go_to_the_import(self, session: AsyncSession, campaign: Calls) -> None:
    campaign.result = switch_state(state="uncovered", pending=[], uncovered=[WISE])
    assert await categories.detect_bank_switch_uncovered(session, uuid4(), NOW) == {
      "id": "bank_switch_uncovered:c9",
      "category": "bank_switch_uncovered",
      "severity": "warning",
      "messageKey": "bank_uncovered_one",
      "messageParams": {"bank": "Wise", "deadline": DEADLINE_PARAM},
      "actionKey": "bank_uncovered_action",
      "actionHref": "/import",
    }
    many = categories.bank_switch_uncovered_notice(switch_state(uncovered=[WISE, PAYPAL]))
    assert many is not None
    assert (many["id"], many["messageKey"]) == (f"bank_switch_uncovered:{digest('b', 'c9')}", "bank_uncovered_many")
    assert many["messageParams"] == {"count": 2, "deadline": DEADLINE_PARAM}

  def test_past_the_deadline_the_old_connection_has_ended(self) -> None:
    notice = categories.bank_switch_uncovered_notice(switch_state(pending=[], uncovered=[WISE], passed=True))
    assert notice == {
      "id": "bank_switch_uncovered:c9:stopped",
      "category": "bank_switch_uncovered",
      "severity": "warning",
      "messageKey": "bank_uncovered_stopped_one",
      "messageParams": {"bank": "Wise"},
      "actionKey": "bank_uncovered_action",
      "actionHref": "/import",
    }
    unnamed = categories.bank_switch_uncovered_notice(switch_state(passed=True, uncovered=[{"connection_id": "a", "bank_name": ""}]))
    assert unnamed is not None
    assert unnamed["messageKey"] == "bank_uncovered_stopped_one_unnamed"
    assert "messageParams" not in unnamed
    many = categories.bank_switch_uncovered_notice(switch_state(passed=True, uncovered=[WISE, PAYPAL]))
    assert many is not None
    assert many["messageKey"] == "bank_uncovered_stopped_many"

  @pytest.mark.asyncio
  async def test_both_come_from_one_read_of_the_state(self, session: AsyncSession, campaign: Calls) -> None:
    campaign.result = switch_state(uncovered=[WISE])
    notices = await categories.detect_bank_switch_notices(session, uuid4(), NOW)
    assert [n["category"] for n in notices] == ["bank_switch_needed", "bank_switch_uncovered"]
    assert len(campaign.seen) == 1

  @pytest.mark.asyncio
  async def test_an_unreadable_state_is_nothing(self, session: AsyncSession, campaign: Calls) -> None:
    campaign.result = RuntimeError("boom")
    assert await categories.detect_bank_switch_needed(session, uuid4(), NOW) is None
    assert await categories.detect_bank_switch_notices(session, uuid4(), NOW) == []


@pytest.mark.asyncio
class TestBrokenBankConnections:
  async def detect(self, session: AsyncSession, tenant: Seeded) -> Notice | None:
    return await categories.detect_broken_bank_connections(session, tenant.company_id)

  async def test_none_is_broken(self, session: AsyncSession, tenant: Seeded) -> None:
    await bank(session, tenant, "active")
    await bank(session, Seeded(tenant.user_id, await second_company(session, tenant), tenant.fiscal_period_id), "expired")
    assert await self.detect(session, tenant) is None

  @pytest.mark.parametrize("provider", [{"aggregator": "enable_banking"}, {"aggregator": "open_payments", "bic": "SWEDSESS"}], ids=["eb", "op"])
  @pytest.mark.parametrize("status", ["expired", "error"])
  async def test_one_is_named_whatever_its_aggregator(self, session: AsyncSession, tenant: Seeded, provider: dict[str, str], status: str) -> None:
    connection = await bank(session, tenant, status, **provider)
    assert await self.detect(session, tenant) == {
      "id": f"bank_connection_broken:{connection}={status}",
      "category": "bank_connection_broken",
      "severity": "error",
      "messageKey": "bank_broken_one",
      "messageParams": {"bank": "SEB"},
      "actionKey": "bank_broken_action",
      "actionHref": "/settings/banking",
    }

  async def test_one_without_a_name_takes_the_unnamed_wording(self, session: AsyncSession, tenant: Seeded) -> None:
    connection = await bank(session, tenant, "expired", None)
    notice = await self.detect(session, tenant)
    assert notice is not None
    assert (notice["id"], notice["messageKey"]) == (f"bank_connection_broken:{connection}=expired", "bank_broken_one_unnamed")
    assert "messageParams" not in notice

  async def test_several_are_one_counted_notice_with_a_bounded_id(self, session: AsyncSession, tenant: Seeded) -> None:
    parts = [f"{await bank(session, tenant, status, name)}={status}" for status, name in (("error", "Nordea"), ("expired", "SEB"))]
    notice = await self.detect(session, tenant)
    assert notice is not None
    assert notice["id"] == f"bank_connection_broken:{digest(*parts)}"
    assert (notice["messageKey"], notice["messageParams"]) == ("bank_broken_many", {"count": 2})

  async def test_the_id_of_thirty_is_short_and_does_not_depend_on_their_order(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    rows = [{"id": f"3f8b2c1a-0000-4000-8000-{i:012d}", "status": "error" if i % 2 else "expired", "bank_name": None} for i in range(30)]
    ids = []
    for order in (rows, rows[::-1]):
      monkeypatch.setattr(categories, "_rows", Calls(order))
      notice = await self.detect(session, tenant)
      assert notice is not None
      ids.append(notice["id"])
    assert ids == [f"bank_connection_broken:{digest(*(f'{r["id"]}={r["status"]}' for r in rows))}"] * 2


@pytest.mark.asyncio
class TestExpiringBankConnections:
  async def detect(self, session: AsyncSession, tenant: Seeded) -> Notice | None:
    return await categories.detect_expiring_bank_connections(session, tenant.company_id, NOW)

  async def test_only_active_connections_count(self, session: AsyncSession, tenant: Seeded) -> None:
    await bank(session, tenant, "expired", consent_expires=NOW + 3 * DAY)
    await bank(session, tenant, "active")
    assert await self.detect(session, tenant) is None

  @pytest.mark.parametrize("provider", [{"aggregator": "enable_banking"}, {"aggregator": "open_payments", "bic": "SWEDSESS"}], ids=["eb", "op"])
  async def test_the_id_holds_the_consent_date_not_the_countdown(self, session: AsyncSession, tenant: Seeded, provider: dict[str, str]) -> None:
    connection = await bank(session, tenant, "active", consent_expires=NOW + 10 * DAY, **provider)
    assert await self.detect(session, tenant) == {
      "id": f"bank_connection_expiring:{connection}=2026-08-29T12:00:00+00:00",
      "category": "bank_connection_expiring",
      "severity": "warning",
      "messageKey": "bank_expiring_one",
      "messageParams": {"bank": "SEB", "days": 10},
      "actionKey": "bank_expiring_action",
      "actionHref": "/settings/banking",
    }

  async def test_several_collapse_to_a_digest(self, session: AsyncSession, tenant: Seeded) -> None:
    parts = [f"{await bank(session, tenant, 'active', name, consent_expires=NOW + 10 * DAY)}=2026-08-29T12:00:00+00:00" for name in ("SEB", "Nordea")]
    await bank(session, tenant, "active", "Handelsbanken", consent_expires=NOW + 30 * DAY)
    notice = await self.detect(session, tenant)
    assert notice is not None
    assert notice["id"] == f"bank_connection_expiring:{digest(*parts)}"
    assert (notice["messageKey"], notice["messageParams"]) == ("bank_expiring_many", {"count": 2})

  async def test_a_consent_further_out_is_nothing(self, session: AsyncSession, tenant: Seeded) -> None:
    await bank(session, tenant, "active", consent_expires=NOW + 30 * DAY)
    assert await self.detect(session, tenant) is None


@pytest.mark.asyncio
class TestSkvDisconnected:
  @pytest.fixture(autouse=True)
  def ombud(self, monkeypatch: pytest.MonkeyPatch) -> Calls:
    monkeypatch.setattr(settings, "SKATTEVERKET_DISABLED", "")
    calls = Calls(False)
    monkeypatch.setattr(skatteverket, "has_skatteverket_ombud_read_access", calls)
    return calls

  async def token(self, session: AsyncSession, tenant: Seeded, **columns: Any) -> None:
    await insert_row(
      session,
      "skatteverket_tokens",
      **{
        "company_id": tenant.company_id,
        "user_id": tenant.user_id,
        "access_token": "ciphertext",
        "refresh_token": "ciphertext",
        "expires_at": datetime(2026, 8, 19, 10, 0, tzinfo=UTC),
        "refresh_count": 1,
        "status": "active",
        **columns,
      },
    )

  async def detect(self, session: AsyncSession, tenant: Seeded) -> Notice | None:
    return await categories.detect_skv_disconnected(session, tenant.user_id, tenant.company_id, NOW)

  async def test_a_dead_session_is_silent_when_the_company_reads_as_ombud(self, session: AsyncSession, tenant: Seeded, ombud: Calls) -> None:
    await self.token(session, tenant, status="needs_reconsent", last_error_at=NOW - DAY)
    ombud.result = True
    assert await self.detect(session, tenant) is None
    assert ombud.seen == [((session, tenant.company_id), {})]

  async def test_no_session_is_no_notice_and_never_asks_about_the_ombud(self, session: AsyncSession, tenant: Seeded, ombud: Calls) -> None:
    other = await colleague(session, tenant)
    await self.token(session, Seeded(other, tenant.company_id, tenant.fiscal_period_id), status="needs_reconsent")
    assert await self.detect(session, tenant) is None
    assert ombud.seen == []

  async def test_a_needed_consent_is_told_by_when_the_error_was_found(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.token(session, tenant, status="needs_reconsent", last_error_at=datetime(2026, 8, 18, 3, 0, tzinfo=UTC))
    assert await self.detect(session, tenant) == {
      "id": "skv_disconnected:needs_reconsent@2026-08-18T03:00:00+00:00",
      "category": "skv_disconnected",
      "severity": "error",
      "messageKey": "skv_disconnected",
      "actionKey": "skv_disconnected_action",
      "actionHref": "/settings/skatteverket",
    }

  @pytest.mark.parametrize(
    "columns",
    [
      {"refresh_token": None, "refresh_count": 0},
      {"refresh_count": 10},
      # A refresh token is still stored, but its 65 minutes are over.
      {"refresh_count": 3},
    ],
    ids=["no refresh token", "refreshes used up", "dead session"],
  )
  async def test_an_expired_session_nothing_can_refresh(self, session: AsyncSession, tenant: Seeded, columns: dict[str, Any]) -> None:
    await self.token(session, tenant, **columns)
    notice = await self.detect(session, tenant)
    assert notice is not None
    assert notice["id"] == "skv_disconnected:expired@2026-08-19T10:00:00+00:00"

  async def test_expired_with_its_refreshes_used_up_inside_the_window(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.token(session, tenant, refresh_count=10, expires_at=datetime(2026, 8, 19, 11, 57, tzinfo=UTC))
    assert await self.detect(session, tenant) is not None

  @pytest.mark.parametrize("expires_at", [datetime(2026, 8, 19, 11, 57, tzinfo=UTC), datetime(2026, 8, 19, 14, 0, tzinfo=UTC)])
  async def test_a_refreshable_or_live_session_is_quiet(self, session: AsyncSession, tenant: Seeded, expires_at: datetime) -> None:
    await self.token(session, tenant, refresh_count=3, expires_at=expires_at)
    assert await self.detect(session, tenant) is None

  async def test_switched_off_for_the_deployment(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.token(session, tenant, status="needs_reconsent")
    monkeypatch.setattr(settings, "SKATTEVERKET_DISABLED", "True")
    assert await self.detect(session, tenant) is None


async def extension_value(session: AsyncSession, tenant: Seeded, extension_id: str, key: str, value: Any) -> None:
  await session.execute(
    text("""
      INSERT INTO extension_data (user_id, company_id, extension_id, key, value) VALUES (:u, :c, :e, :k, CAST(:v AS jsonb))
      ON CONFLICT (company_id, extension_id, key) DO UPDATE SET value = EXCLUDED.value
    """),
    {"u": tenant.user_id, "c": tenant.company_id, "e": extension_id, "k": key, "v": json.dumps(value)},
  )


@pytest.mark.asyncio
class TestBackupFailing:
  async def store(self, session: AsyncSession, tenant: Seeded, **values: Any) -> None:
    for key, value in values.items():
      await extension_value(session, tenant, "cloud-backup", key, value)

  async def detect(self, session: AsyncSession, tenant: Seeded) -> Notice | None:
    return await categories.detect_backup_failing(session, tenant.company_id)

  async def test_nothing_connected(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await self.detect(session, tenant) is None

  async def test_healthy(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.store(session, tenant, google_drive_connection={"status": "active"}, google_drive_schedule={"last_auto_sync_status": "success"})
    assert await self.detect(session, tenant) is None

  async def test_asks_for_a_new_sign_in_when_that_is_all_that_fails(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.store(session, tenant, google_drive_connection={"status": "needs_reauth", "needs_reauth_at": "2026-08-17T00:00:00Z"})
    assert await self.detect(session, tenant) == {
      "id": "backup_failing:google_drive=reauth",
      "category": "backup_failing",
      "severity": "error",
      "messageKey": "backup_reauth",
      "messageParams": {"provider": "Google Drive"},
      "actionKey": "backup_action",
      "actionHref": "/import#cloud-backup",
    }

  async def test_the_id_stays_while_the_cron_stamps_the_same_incident_again(self, session: AsyncSession, tenant: Seeded) -> None:
    for stamped in ("2026-08-18T02:00:00Z", "2026-08-19T02:00:00Z"):
      await self.store(
        session,
        tenant,
        google_drive_connection={"status": "active"},
        google_drive_schedule={"last_auto_sync_status": "error", "last_auto_sync_at": stamped},
      )
      notice = await self.detect(session, tenant)
      assert notice is not None
      assert notice["id"] == "backup_failing:google_drive=sync_error"

  async def test_two_failing_destinations_are_one_notice(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.store(
      session,
      tenant,
      google_drive_connection={"status": "needs_reauth"},
      dropbox_connection={"status": "active"},
      dropbox_schedule={"last_auto_sync_status": "error"},
    )
    notice = await self.detect(session, tenant)
    assert notice is not None
    assert notice["id"] == "backup_failing:dropbox=sync_error,google_drive=reauth"
    assert (notice["messageKey"], notice["messageParams"]) == ("backup_failing", {"provider": "Google Drive + Dropbox"})

  async def test_a_schedule_without_a_connection_is_ignored(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.store(session, tenant, dropbox_schedule={"last_auto_sync_status": "error"})
    assert await self.detect(session, tenant) is None

  async def test_an_integration_that_is_not_enabled_is_never_read(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.store(session, tenant, google_drive_connection={"status": "needs_reauth"})
    monkeypatch.setattr(settings, "INTEGRATIONS_ENABLED", "")
    assert await self.detect(session, tenant) is None


@pytest.mark.asyncio
class TestOtherAccountHint:
  @pytest.mark.parametrize("shown", [True, False])
  async def test_shapes_the_hint_when_the_detector_fires(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, shown: bool) -> None:
    calls = Calls(shown)
    monkeypatch.setattr(other_account_hint, "should_show_other_account_hint", calls)
    notice = await categories.detect_other_account_hint(session, tenant.company_id, tenant.user_id)
    assert calls.seen == [((session, tenant.user_id), {})]
    assert notice == (
      {
        "id": "other_account_hint",
        "category": "other_account_hint",
        "severity": "warning",
        "messageKey": "other_account_hint",
        "actionKey": "other_account_hint_action",
        "actionHref": "/login",
      }
      if shown
      else None
    )


@pytest.mark.asyncio
class TestSoftFail:
  @pytest.mark.parametrize("name", DETECTORS)
  async def test_a_refused_statement_is_none_and_the_transaction_goes_on(
    self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch, name: str
  ) -> None:
    """A failed fiscal year count is never read as "no fiscal year" either."""
    failures = Mock()

    async def refused(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
      failures()
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(categories, "_rows", refused)
    monkeypatch.setattr(other_account_hint, "should_show_other_account_hint", refused)
    assert await DETECTORS[name](session, tenant) is None
    failures.assert_called_once()
    assert await scalars(session, "SELECT 1") == [1]

  @pytest.mark.parametrize("name", DETECTORS)
  async def test_never_raises_when_the_session_itself_does(self, tenant: Seeded, name: str) -> None:
    exploded = Mock()
    exploded.begin_nested.side_effect = RuntimeError("client exploded")
    assert await DETECTORS[name](exploded, tenant) is None


@pytest.mark.asyncio
class TestPosConnectionAction:
  async def pos(self, session: AsyncSession, company_id: UUID, venue: str = "Restaurang Exempel", **columns: Any) -> str:
    return await insert_row(
      session,
      "pos_connections",
      **{
        "company_id": company_id,
        "provider": "heynow",
        "provider_name": "Heynow",
        "venue_ref": uuid4().hex[:16],
        "venue_name": venue,
        "connection_handle": f"pos_{uuid4().hex}",
        "status": "active",
        "health": "action_required",
        "sync_from": datetime(2026, 9, 1, tzinfo=UTC).date(),
        **columns,
      },
    )

  async def test_quiet_when_no_active_connection_waits_for_a_person(self, session: AsyncSession, tenant: Seeded) -> None:
    await self.pos(session, tenant.company_id, health="ok")
    await self.pos(session, tenant.company_id, status="disconnected", ended_at=NOW)
    await self.pos(session, await second_company(session, tenant))
    assert await categories.detect_pos_connection_action(session, tenant.company_id) is None

  async def test_names_the_one_venue(self, session: AsyncSession, tenant: Seeded) -> None:
    connection = await self.pos(session, tenant.company_id)
    assert await categories.detect_pos_connection_action(session, tenant.company_id) == {
      "id": f"pos_connection_action:{connection}",
      "category": "pos_connection_action",
      "severity": "error",
      "messageKey": "pos_action_one",
      "messageParams": {"venue": "Restaurang Exempel"},
      "actionKey": "pos_action_action",
      "actionHref": "/settings/pos",
    }

  async def test_several_venues_are_one_counted_notice(self, session: AsyncSession, tenant: Seeded) -> None:
    connections = [await self.pos(session, tenant.company_id, venue) for venue in ("A", "B")]
    notice = await categories.detect_pos_connection_action(session, tenant.company_id)
    assert notice is not None
    assert notice["id"] == f"pos_connection_action:{digest(*connections)}"
    assert (notice["messageKey"], notice["messageParams"]) == ("pos_action_many", {"count": 2})


@pytest.mark.asyncio
class TestNoFiscalYear:
  async def test_points_a_company_without_any_to_the_fiscal_year_settings(self, session: AsyncSession, tenant: Seeded) -> None:
    empty = await second_company(session, tenant)
    assert await categories.detect_no_fiscal_year(session, empty) == {
      "id": "no_fiscal_year:0",
      "category": "no_fiscal_year",
      "severity": "warning",
      "messageKey": "no_fiscal_year",
      "actionKey": "no_fiscal_year_action",
      "actionHref": "/settings/fiscal-years",
    }

  async def test_quiet_once_any_exists(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await categories.detect_no_fiscal_year(session, tenant.company_id) is None


@pytest.mark.asyncio
class TestSkvUnexplained:
  async def latest(self, session: AsyncSession, tenant: Seeded, unexplained: float | None, external: float | None = 1000) -> None:
    value = {
      "as_of": "2026-08-19T04:00:00Z",
      "computed_at": "2026-08-19T04:00:05Z",
      "external_balance": external,
      "ledger_balance": 900,
      "unexplained_difference": unexplained,
      "counts": {"proposed": 0, "unmatched_external": 1, "unmatched_ledger": 0},
    }
    await extension_value(session, tenant, "skatteverket", "skattekonto_reconciliation_latest", value)

  async def detect(self, session: AsyncSession, tenant: Seeded) -> Notice | None:
    return await categories.detect_skv_unexplained(session, tenant.company_id)

  async def test_nothing_without_a_summary_or_within_the_tolerance(self, session: AsyncSession, tenant: Seeded) -> None:
    assert await self.detect(session, tenant) is None
    await self.latest(session, tenant, 0.4)
    assert await self.detect(session, tenant) is None

  @pytest.mark.parametrize(
    ("unexplained", "whole", "amount"),
    [
      (-1234.56, "-1235", "−1\u00a0234,56\u00a0kr"),
      (1234.5, "+1235", "1\u00a0234,50\u00a0kr"),
      # Math.round sends exact halves up.
      (-1234.5, "-1234", "−1\u00a0234,50\u00a0kr"),
    ],
  )
  async def test_the_amount_and_its_whole_krona_id(self, session: AsyncSession, tenant: Seeded, unexplained: float, whole: str, amount: str) -> None:
    await self.latest(session, tenant, unexplained)
    assert await self.detect(session, tenant) == {
      "id": f"skv_unexplained:{whole}",
      "category": "skv_unexplained",
      "severity": "warning",
      "messageKey": "skv_unexplained",
      "messageParams": {"amount": amount},
      "actionKey": "skv_unexplained_action",
      "actionHref": "/reconciliation?account=skattekonto",
    }

  @pytest.mark.parametrize(("tolerance", "shown"), [(50, False), (39.5, True), ("50", True), (True, True)])
  async def test_honours_the_configured_tolerance(self, session: AsyncSession, tenant: Seeded, tolerance: Any, shown: bool) -> None:
    await self.latest(session, tenant, 40)
    await extension_value(session, tenant, "skatteverket", "skattekonto_drift_tolerance", tolerance)
    assert (await self.detect(session, tenant) is not None) is shown

  async def test_an_integration_that_is_not_enabled_is_never_read(self, session: AsyncSession, tenant: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.latest(session, tenant, 40)
    monkeypatch.setattr(settings, "INTEGRATIONS_ENABLED", "")
    assert await self.detect(session, tenant) is None


def test_every_category_has_a_place_in_the_order() -> None:
  assert sorted(NOTICE_PRIORITY) == sorted(NOTICE_CATEGORIES)


def notice(category: Any, notice_id: str) -> Notice:
  return {"id": notice_id, "category": category, "severity": "warning", "messageKey": category, "actionKey": f"{category}_action", "actionHref": "/x"}


DETECTED = {
  "no_fiscal_year": "detect_no_fiscal_year",
  "broken": "detect_broken_bank_connections",
  "switch": "detect_bank_switch_notices",
  "skv": "detect_skv_disconnected",
  "pos": "detect_pos_connection_action",
  "backup": "detect_backup_failing",
  "expiring": "detect_expiring_bank_connections",
  "unexplained": "detect_skv_unexplained",
  "other": "detect_other_account_hint",
}


@pytest.fixture
def detected(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  """What each detector answers: nothing, until a test says otherwise."""
  calls = {name: Calls([] if name == "switch" else None) for name in DETECTED}
  for name, function in DETECTED.items():
    monkeypatch.setattr(categories, function, calls[name])
  return calls


async def dismiss(session: AsyncSession, tenant: Seeded, notice_id: str) -> None:
  await repository.dismiss_notice(session, tenant.company_id, tenant.user_id, notice_id)


async def shown(session: AsyncSession, tenant: Seeded, **options: Any) -> list[str]:
  return [n["id"] for n in await get_company_notices(session, tenant.company_id, user_id=tenant.user_id, **options)]


async def dismissals(session: AsyncSession, tenant: Seeded) -> list[str]:
  return await scalars(session, "SELECT notice_id FROM notice_dismissals WHERE company_id = :c ORDER BY notice_id", c=tenant.company_id)


@pytest.mark.asyncio
class TestGetCompanyNotices:
  async def test_nothing_is_degraded(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    assert await shown(session, tenant) == []

  async def test_the_documented_order(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    for name, category in {
      "other": "other_account_hint",
      "expiring": "bank_connection_expiring",
      "unexplained": "skv_unexplained",
      "broken": "bank_connection_broken",
      "backup": "backup_failing",
      "skv": "skv_disconnected",
      "pos": "pos_connection_action",
      "no_fiscal_year": "no_fiscal_year",
    }.items():
      detected[name].result = notice(category, f"{category}:1")
    detected["switch"].result = [notice("bank_switch_uncovered", "bank_switch_uncovered:u1"), notice("bank_switch_needed", "bank_switch_needed:c1")]
    found = await get_company_notices(session, tenant.company_id, user_id=tenant.user_id)
    assert [n["category"] for n in found] == [
      # Nothing can be booked without a fiscal year.
      "no_fiscal_year",
      "bank_connection_broken",
      # The switch has a date on it: below a failed connection, above an expiring consent.
      "bank_switch_needed",
      "bank_switch_uncovered",
      "skv_disconnected",
      # Sales that stop arriving outrank a failing copy.
      "pos_connection_action",
      "backup_failing",
      "bank_connection_expiring",
      "skv_unexplained",
      "other_account_hint",
    ]

  async def test_hides_what_this_user_dismissed_here(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    detected["broken"].result = notice("bank_connection_broken", "broken:1")
    detected["skv"].result = notice("skv_disconnected", "skv:1")
    await dismiss(session, tenant, "broken:1")
    # Another person's dismissal, and this person's in another company, say nothing here.
    await repository.dismiss_notice(session, tenant.company_id, await colleague(session, tenant), "skv:1")
    await repository.dismiss_notice(session, await second_company(session, tenant), tenant.user_id, "skv:1")
    assert await shown(session, tenant) == ["skv:1"]

  async def test_a_changed_state_shows_again(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    detected["broken"].result = notice("bank_connection_broken", "broken:2")
    await dismiss(session, tenant, "broken:1")
    assert await shown(session, tenant) == ["broken:2"]

  async def test_an_unreadable_dismissal_shows_everything(
    self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    detected["broken"].result = notice("bank_connection_broken", "broken:1")
    await dismiss(session, tenant, "broken:1")
    monkeypatch.setattr(repository, "dismissed_notice_ids", Calls(RuntimeError("boom")))
    assert await shown(session, tenant) == ["broken:1"]

  async def test_passes_the_caller_to_what_is_read_per_user(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    await shown(session, tenant, now=NOW)
    assert detected["skv"].seen == [((session, tenant.user_id, tenant.company_id, NOW), {})]
    assert detected["expiring"].seen == [((session, tenant.company_id, NOW), {})]
    assert detected["switch"].seen == [((session, tenant.company_id, NOW), {})]
    assert detected["other"].seen == [((session, tenant.company_id, tenant.user_id), {})]

  async def test_on_real_rows(self, client: httpx.AsyncClient, session: AsyncSession, tenant: Seeded) -> None:
    connection = await bank(session, tenant, "expired")
    found = (await client.get("/hem/notices")).json()["data"]
    assert [n["id"] for n in found] == [f"bank_connection_broken:{connection}=expired"]
    await client.post("/notices/dismiss", json={"notice_id": found[0]["id"]})
    assert (await client.get("/hem/notices")).json()["data"] == []


BACKUP_ID = "backup_failing:google_drive=sync_error"


@pytest.mark.asyncio
class TestStaleDismissals:
  """The backup's id is the same for every incident, so it shows again only because its dismissal is reaped."""

  async def test_a_lasting_failure_stays_dismissed(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    detected["backup"].result = notice("backup_failing", BACKUP_ID)
    await dismiss(session, tenant, BACKUP_ID)
    assert await shown(session, tenant) == []
    assert await shown(session, tenant) == []
    assert await dismissals(session, tenant) == [BACKUP_ID]

  async def test_a_healthy_category_loses_its_dismissals_this_users_alone(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    await dismiss(session, tenant, BACKUP_ID)
    await repository.dismiss_notice(session, tenant.company_id, await colleague(session, tenant), BACKUP_ID)
    assert await shown(session, tenant) == []
    assert await scalars(session, "SELECT user_id FROM notice_dismissals WHERE company_id = :c AND user_id = :u", c=tenant.company_id, u=tenant.user_id) == []
    assert await dismissals(session, tenant) == [BACKUP_ID]

  async def test_the_reap_can_wait_until_after_the_answer(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    await dismiss(session, tenant, BACKUP_ID)
    deferred: list[Callable[[], Awaitable[None]]] = []
    assert await shown(session, tenant, defer_reap=deferred.append) == []
    assert len(deferred) == 1
    assert await dismissals(session, tenant) == [BACKUP_ID]
    await deferred[0]()
    assert await dismissals(session, tenant) == []

  async def test_a_new_failure_after_a_healthy_spell_shows(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    failing = notice("backup_failing", BACKUP_ID)
    await dismiss(session, tenant, BACKUP_ID)
    for answer, ids in ((failing, []), (None, []), (failing, [BACKUP_ID])):
      detected["backup"].result = answer
      assert await shown(session, tenant) == ids

  async def test_the_other_account_hint_is_never_reaped(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls]) -> None:
    await dismiss(session, tenant, "other_account_hint")
    await shown(session, tenant)
    assert await dismissals(session, tenant) == ["other_account_hint"]

  async def test_a_failed_reap_still_answers(self, session: AsyncSession, tenant: Seeded, detected: dict[str, Calls], monkeypatch: pytest.MonkeyPatch) -> None:
    detected["broken"].result = notice("bank_connection_broken", "bank_connection_broken:c1=expired")
    await dismiss(session, tenant, BACKUP_ID)

    async def refused(session: AsyncSession, *_: Any) -> None:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(aggregate.repository, "delete_notice_dismissals", refused)
    assert await shown(session, tenant) == ["bank_connection_broken:c1=expired"]
    assert await dismissals(session, tenant) == [BACKUP_ID]
