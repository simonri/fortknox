"""The pure decisions behind two notices (port of src/lib/notices/predicates.ts). The web's copy, with the two predicates only
pages ask (skvConnectionState, skvAuthErrorNeedsReconnect), is apps/web/src/lib/notices/predicates.ts."""

import math
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, TypedDict

_DAY_MS = 24 * 60 * 60 * 1000


class ExpiringBankConnection(TypedDict):
  id: str
  bank_name: str
  days_left: int


def _epoch_ms(at: datetime) -> int:
  # A JS Date holds whole milliseconds.
  return math.floor(at.timestamp() * 1000)


def expiring_bank_connections_from(rows: Iterable[Mapping[str, Any]], now: datetime | None = None) -> list[ExpiringBankConnection]:
  """expiringBankConnectionsFrom: the connections whose consent (`consent_expires`, a datetime) runs out within (0, 14] days, a
  started day counted whole. Hem's Bevaka row runs the same day count."""
  now_ms = _epoch_ms(now or datetime.now(UTC))
  result: list[ExpiringBankConnection] = []
  for row in rows:
    expires: datetime | None = row["consent_expires"]
    if expires is None:
      continue
    days_left = math.ceil((_epoch_ms(expires) - now_ms) / _DAY_MS)
    if 0 < days_left <= 14:
      result.append({"id": str(row["id"]), "bank_name": row["bank_name"] or "", "days_left": days_left})
  return result


def skv_status_needs_reconnect(
  *, connected: bool = False, ombud: bool = False, disabled: bool = False, needs_reconsent: bool = False, expired: bool = False, can_refresh: bool = False
) -> bool:
  """skvStatusNeedsReconnect: a Skatteverket connection exists, is not switched off for the deployment, and was flagged
  needs_reconsent or has an expired access token with nothing left to refresh it with. Never while the company's reads run on
  the platform's ombud grant: the personal session then only matters for signing, which asks for BankID on its own."""
  return connected and not disabled and not ombud and (needs_reconsent or (expired and not can_refresh))
