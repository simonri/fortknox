"""Which connections an hourly sync run takes, and the run's lookback window (ports of
src/extensions/general/enable-banking/lib/cron-plan.ts and cron-lookback.ts, ported early by banking.api.01).

A connection is DUE when it was never synced or last synced about a day ago (23 h, so the hourly runs drift
nothing); due connections go oldest first, and the batch limit applies after the entitlement filter, so free-tier
rows cannot occupy the head of the queue.
"""

import math
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, date, datetime
from typing import Any

from api.cash_accounts.mirror_card_account import is_synced_account
from api.common.invariants.iso_date import is_iso_date_shaped
from api.open_banking.history_window import parse_utc_day

SYNC_DUE_AFTER_MS = 23 * 60 * 60 * 1000
INCREMENTAL_LOOKBACK_DAYS = 7
MAX_LOOKBACK_DAYS = 90
_DAY_MS = 24 * 60 * 60 * 1000


def to_ms(value: Any) -> float | None:
  """new Date(value).getTime(); None for a missing or unparseable value."""
  if value is None:
    return None
  if isinstance(value, datetime):
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.timestamp() * 1000
  try:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
  except ValueError:
    return None
  if parsed.tzinfo is None:
    parsed = parsed.replace(tzinfo=UTC)
  return parsed.timestamp() * 1000


def _js_round_tenths(value: float) -> float:
  """Math.round(x * 10) / 10."""
  return math.floor(value * 10 + 0.5) / 10


def plan_bank_sync_run(
  connections: Sequence[Mapping[str, Any]], entitled_company_ids: AbstractSet[str], now: float, max_connections: int, *, sunset: bool = False
) -> dict[str, Any]:
  """planBankSyncRun: every connection lands in exactly one bucket. `sunset`: the Enable Banking feed is over
  (enable_banking_sunset), so nothing is selected and the run makes no provider call."""
  if sunset:
    return {
      "selected": [],
      "stats": {
        "sunset": len(connections),
        "eligible": 0,
        "notEntitled": 0,
        "noAccounts": 0,
        "fresh": 0,
        "coolingDown": 0,
        "due": 0,
        "selected": 0,
        "deferredByBatchLimit": 0,
        "oldestOverdueHours": 0,
      },
    }
  due_before = now - SYNC_DUE_AFTER_MS
  due: list[Mapping[str, Any]] = []
  not_entitled = no_accounts = fresh = cooling_down = 0
  oldest_overdue_ms = 0.0
  for connection in connections:
    if str(connection["company_id"]) not in entitled_company_ids:
      not_entitled += 1
      continue
    accounts = connection.get("accounts_data") or []
    # The same rule the sync applies: a mirror card account switched on is still nothing to fetch.
    if not any(isinstance(a, dict) and is_synced_account(a) for a in accounts):
      no_accounts += 1
      continue
    last_synced = to_ms(connection.get("last_synced_at"))
    if last_synced is not None and last_synced > due_before:
      fresh += 1
      continue
    if last_synced is not None:
      oldest_overdue_ms = max(oldest_overdue_ms, due_before - last_synced)
    lease_until = to_ms(connection.get("sync_lease_until")) or 0
    if lease_until > now:
      cooling_down += 1
      continue
    due.append(connection)

  def synced_at(c: Mapping[str, Any]) -> float:
    ms = to_ms(c.get("last_synced_at"))
    return ms if ms is not None else -math.inf

  due.sort(key=lambda c: (synced_at(c), str(c["id"])))
  selected = due[:max_connections]
  return {
    "selected": selected,
    "stats": {
      "sunset": 0,
      "eligible": len(connections) - not_entitled,
      "notEntitled": not_entitled,
      "noAccounts": no_accounts,
      "fresh": fresh,
      "coolingDown": cooling_down,
      "due": len(due),
      "selected": len(selected),
      "deferredByBatchLimit": len(due) - len(selected),
      "oldestOverdueHours": _js_round_tenths(oldest_overdue_ms / 3_600_000),
    },
  }


def incremental_lookback_days(last_synced_at: Any, now: float) -> int:
  """The routine window (7 days), widened to cover the whole gap since the last sync (a lapsed subscription paid
  again, a renewed consent) up to the PSD2 maximum of 90."""
  if not last_synced_at:
    return INCREMENTAL_LOOKBACK_DAYS
  synced_at = to_ms(last_synced_at)
  if synced_at is None:
    return INCREMENTAL_LOOKBACK_DAYS
  days_since = math.ceil(max(0, now - synced_at) / _DAY_MS)
  return min(MAX_LOOKBACK_DAYS, max(INCREMENTAL_LOOKBACK_DAYS, days_since + 1))


def cron_lookback_days(connection: Mapping[str, Any], now: float) -> int:
  """cronLookbackDays: how far back the cron asks the bank. While the first import is still owed it starts at the date saved
  with the account selection (initial_sync_requested_from), else MAX_LOOKBACK_DAYS; every later sync takes the incremental
  window. Gated on initial_sync_completed_at, not last_synced_at: a manual "Synka" does not backfill."""
  if connection.get("initial_sync_completed_at"):
    return incremental_lookback_days(connection.get("last_synced_at"), now)
  return _first_import_lookback_days(connection.get("initial_sync_requested_from"), now)


def _first_import_lookback_days(requested_from: Any, now: float) -> int:
  """Whole days back to the saved start date, so now minus these days is that date again; never under one day."""
  day = requested_from.isoformat() if isinstance(requested_from, date) else requested_from
  if not is_iso_date_shaped(day):
    return MAX_LOOKBACK_DAYS
  start = parse_utc_day(day)
  if start is None:
    return MAX_LOOKBACK_DAYS
  return max(1, math.floor((now - start) / _DAY_MS))
