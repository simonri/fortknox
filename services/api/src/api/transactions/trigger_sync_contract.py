"""What every bank sync door shares, whichever aggregator reads the connection (port of the values of
src/lib/bank-sync/trigger-sync-contract.ts, whose result types are the dicts the runners document).

bank_connections.sync_lease_until carries two meanings told apart by length: an ordinary claim is SYNC_COOLDOWN_MS long,
anything longer is a bank cooldown. Core, because both api.transactions.bank_feed_lease and api.open_banking.sync_lease read
the column with this rule."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from api.common.format import parse_iso_epoch_ms

SYNC_COOLDOWN_MS = 15 * 60 * 1000
"""How long an ordinary claim holds the lease, and how long after a sync the data counts as fresh."""


def iso_ms(ms: float) -> str:
  """new Date(ms).toISOString()."""
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rate_limit_hold_until(connection: Mapping[str, Any], now: float) -> float | None:
  """rateLimitHoldUntil: when the held lease is a bank cooldown, the instant it ends (epoch ms); otherwise None. Every
  ordinary claim or hold is SYNC_COOLDOWN_MS at most, so a lease ending later than one ordinary window from now can only be
  the bank's limit."""
  value = connection.get("sync_lease_until")
  if not value:
    return None
  until: float | None = value.timestamp() * 1000 if isinstance(value, datetime) else parse_iso_epoch_ms(str(value))
  return until if until is not None and until - now > SYNC_COOLDOWN_MS else None
