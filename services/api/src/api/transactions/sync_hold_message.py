"""What a person reads when a bank sync is held back (src/lib/bank-sync/sync-hold-message.ts, banking.api.13).

rateLimitMessages and retryAfterSeconds are ported (early, by banking.delta.08: the Enable Banking sync route words its 429
with them). The TS formatted the time with Intl.DateTimeFormat in Europe/Stockholm: `13:00` the same Stockholm day,
otherwise the day first (`21 sep. 08:00` in sv-SE, `21 Sept 08:00` in en-GB). Node's ICU month abbreviations are spelled
out below; docs/port/tools/parity/record_banking_rate_limit_message.py pins them against Accounted.

syncHoldMessage is still a stub (docs/port/manifest/stubs/platform.csv). api.common.error_messages asks it about every
structured error, so it does not raise PortStub: it answers None ("no sentence of its own"), which keeps the registry's
sentence for a held-back sync until banking.api.13 ports the real one and closes the stubs row.
"""

import math
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_SV_SHORT_MONTHS = ("jan.", "feb.", "mars", "apr.", "maj", "juni", "juli", "aug.", "sep.", "okt.", "nov.", "dec.")
_EN_GB_SHORT_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec")
_MINUTE_MS = 60_000


def retry_after_seconds(until: float, now: float) -> int:
  return max(1, math.ceil((until - now) / 1000))


def _local(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC).astimezone(_STOCKHOLM)


def _stockholm_clock(at: float, now: float, locale: Literal["sv-SE", "en-GB"]) -> str:
  """'13:00' the same Stockholm day, otherwise the day first: '21 sep. 08:00'. A hold that ends inside a minute is worded
  as the next whole minute: "at the earliest" never names a minute in which the hold still stands."""
  local = _local(math.ceil(at / _MINUTE_MS) * _MINUTE_MS)
  time = f"{local.hour:02d}:{local.minute:02d}"
  if local.date() == _local(now).date():
    return time
  months = _SV_SHORT_MONTHS if locale == "sv-SE" else _EN_GB_SHORT_MONTHS
  return f"{local.day} {months[local.month - 1]} {time}"


def rate_limit_messages(until: float, now: float) -> dict[str, str]:
  """`{sv, en}`. The time is worded as "at the earliest" in every case: it is our cooldown (the bank's Retry-After
  when it sent one, bounded backoff otherwise), and it must never read as the bank's confirmed reset time."""
  sv_at = _stockholm_clock(until, now, "sv-SE")
  en_at = _stockholm_clock(until, now, "en-GB")
  return {
    "sv": f"Banken begränsar just nu hur ofta vi får hämta transaktioner. Försök igen tidigast {sv_at}. Anslutningen behöver inte förnyas.",
    "en": "The bank is temporarily limiting how often we can fetch transactions. "
    + f"Try again at {en_at} (Swedish time) at the earliest. The connection does not need renewing.",
  }


def sync_hold_message(code: Any, details: Any, locale: Literal["sv", "en"], now: float | None = None) -> str | None:
  """PortStub("src/lib/bank-sync/sync-hold-message.ts:syncHoldMessage"), non-throwing: None for every code."""
  del code, details, locale, now
  return None
