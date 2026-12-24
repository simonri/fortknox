"""Port of src/extensions/general/enable-banking/lib/__tests__/cron-plan.test.ts (9 cases): planBankSyncRun
(api.open_banking.cron_plan.plan_bank_sync_run, ported early by banking.api.01)."""

from datetime import UTC, datetime
from typing import Any

from api.open_banking.cron_plan import SYNC_DUE_AFTER_MS, plan_bank_sync_run

NOW = datetime(2026, 9, 2, 5, tzinfo=UTC).timestamp() * 1000
HOUR_MS = 60 * 60 * 1000
ENTITLED = {"paid"}


def ago(ms: float) -> str:
  return datetime.fromtimestamp((NOW - ms) / 1000, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def row(id_: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "company_id": "paid",
    "last_synced_at": None,
    "sync_lease_until": "1970-01-01T00:00:00.000Z",
    "accounts_data": [{"uid": "acc", "enabled": True}],
    **overrides,
  }


def ids(plan: dict[str, Any]) -> list[str]:
  return [c["id"] for c in plan["selected"]]


class TestPlanBankSyncRun:
  def test_puts_every_connection_in_the_sunset_bucket_and_selects_nothing_once_the_enable_banking_feed_has_ended(self) -> None:
    rows = [row("due", last_synced_at=ago(30 * HOUR_MS)), row("never"), row("free", company_id="free")]
    plan = plan_bank_sync_run(rows, ENTITLED, NOW, 300, sunset=True)
    assert plan["selected"] == []
    assert plan["stats"] == {
      "sunset": 3,
      "eligible": 0,
      "notEntitled": 0,
      "noAccounts": 0,
      "fresh": 0,
      "coolingDown": 0,
      "due": 0,
      "selected": 0,
      "deferredByBatchLimit": 0,
      "oldestOverdueHours": 0,
    }
    # Without the flag the same rows plan as before, with an empty sunset bucket.
    stats = plan_bank_sync_run(rows, ENTITLED, NOW, 300)["stats"]
    assert (stats["sunset"], stats["due"], stats["notEntitled"]) == (0, 2, 1)

  def test_takes_never_synced_connections_first_then_the_oldest_sync(self) -> None:
    plan = plan_bank_sync_run(
      [row("old", last_synced_at=ago(30 * HOUR_MS)), row("never-b"), row("oldest", last_synced_at=ago(80 * HOUR_MS)), row("never-a")],
      ENTITLED,
      NOW,
      300,
    )
    assert ids(plan) == ["never-a", "never-b", "oldest", "old"]

  def test_keeps_a_connection_on_its_hour_due_one_hour_short_of_a_day(self) -> None:
    # Synced at 05:03 yesterday, the 05:00 run must take it.
    synced_yesterday = ago(24 * HOUR_MS - 3 * 60 * 1000)
    plan = plan_bank_sync_run([row("daily", last_synced_at=synced_yesterday)], ENTITLED, NOW, 300)
    assert plan["stats"]["due"] == 1
    assert plan["stats"]["fresh"] == 0
    assert SYNC_DUE_AFTER_MS < 24 * HOUR_MS

  def test_does_not_take_a_connection_twice_in_a_day(self) -> None:
    plan = plan_bank_sync_run([row("fresh", last_synced_at=ago(22 * HOUR_MS))], ENTITLED, NOW, 300)
    assert plan["selected"] == []
    assert plan["stats"]["fresh"] == 1
    assert plan["stats"]["due"] == 0

  def test_excludes_companies_without_the_bank_sync_grant_and_says_so(self) -> None:
    plan = plan_bank_sync_run([row("free", company_id="free"), row("paid")], ENTITLED, NOW, 300)
    assert ids(plan) == ["paid"]
    assert plan["stats"]["eligible"] == 1
    assert plan["stats"]["notEntitled"] == 1

  def test_applies_the_batch_limit_after_every_exclusion_and_counts_what_it_deferred(self) -> None:
    rows = [
      row("free", company_id="free"),
      row("a", last_synced_at=ago(50 * HOUR_MS)),
      row("b", last_synced_at=ago(40 * HOUR_MS)),
      row("c", last_synced_at=ago(30 * HOUR_MS)),
    ]
    plan = plan_bank_sync_run(rows, ENTITLED, NOW, 2)
    assert ids(plan) == ["a", "b"]
    assert {k: plan["stats"][k] for k in ("due", "selected", "deferredByBatchLimit")} == {"due": 3, "selected": 2, "deferredByBatchLimit": 1}

  def test_keeps_a_held_lease_out_of_the_batch_but_in_the_overdue_age(self) -> None:
    plan = plan_bank_sync_run([row("cooling", last_synced_at=ago(47 * HOUR_MS), sync_lease_until=ago(-2 * HOUR_MS))], ENTITLED, NOW, 300)
    assert plan["selected"] == []
    assert {k: plan["stats"][k] for k in ("coolingDown", "due", "oldestOverdueHours")} == {"coolingDown": 1, "due": 0, "oldestOverdueHours": 24}

  def test_counts_a_connection_whose_only_switched_on_account_is_a_mirror_card_account_as_nothing_to_fetch(self) -> None:
    card = {"uid": "card", "name": "SVEA_MQ_Debit_B2B", "enabled": True}
    plan = plan_bank_sync_run(
      [
        row("card-only", accounts_data=[{"uid": "main", "iban": "SE1", "enabled": False}, card]),
        row("main-and-card", accounts_data=[{"uid": "main", "iban": "SE2", "enabled": True}, card]),
      ],
      ENTITLED,
      NOW,
      300,
    )
    assert ids(plan) == ["main-and-card"]
    assert (plan["stats"]["noAccounts"], plan["stats"]["due"]) == (1, 1)

  def test_puts_every_connection_in_exactly_one_bucket(self) -> None:
    rows = [
      row("free", company_id="free"),
      row("no-accounts", accounts_data=[{"uid": "acc", "enabled": False}]),
      row("fresh", last_synced_at=ago(HOUR_MS)),
      row("cooling", sync_lease_until=ago(-HOUR_MS)),
      row("due"),
    ]
    stats = plan_bank_sync_run(rows, ENTITLED, NOW, 300)["stats"]
    assert stats["notEntitled"] + stats["noAccounts"] + stats["fresh"] + stats["coolingDown"] + stats["due"] == len(rows)
