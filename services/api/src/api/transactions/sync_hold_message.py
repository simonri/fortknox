"""What a person reads when a bank sync is held back: a sync was started within the cooldown (BANK_SYNC_COOLDOWN), the
bank limits how often the consent is read (BANK_RATE_LIMITED), or the bank is busy for a moment (BANK_THROTTLED). Port of
src/lib/bank-sync/sync-hold-message.ts.

The registry's English sentences are written for agents and point at the field the time is in (next_allowed_at); a person
gets the time itself. Every door that words a hold for a person words it here: api.common.error_messages and the Enable
Banking sync route.

The TS formatted the time with Intl.DateTimeFormat in Europe/Stockholm: `13:00` the same Stockholm day, otherwise the day
first (`21 sep. 08:00` in sv-SE, `21 Sept 08:00` in en-GB). Node's ICU month abbreviations are spelled out below;
docs/port/tools/parity/record_banking_rate_limit_message.py pins them against Accounted.
"""

import math
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from api.integrations.js_date import js_date_ms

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


def sync_cooldown_messages(until: float, now: float) -> dict[str, str]:
  """`{sv, en}`: a sync was started within the cooldown. Says no more than that: the code also answers while a sync is
  running and after one that failed (the lease is taken before the bank is called), so it never claims the rows are
  fresh."""
  return {
    "sv": f"En synkning startades nyligen. Du kan synka igen tidigast {_stockholm_clock(until, now, 'sv-SE')}.",
    "en": f"A sync was started recently. You can sync again at {_stockholm_clock(until, now, 'en-GB')} (Swedish time) at the earliest.",
  }


SYNC_HOLD_UNTIMED: Mapping[str, Mapping[str, str]] = {
  "BANK_SYNC_COOLDOWN": {
    "sv": "En synkning startades nyligen. Vänta en kvart mellan synkningarna.",
    "en": "A sync was started recently. Wait a quarter of an hour between syncs.",
  },
  "BANK_RATE_LIMITED": {
    "sv": "Banken begränsar just nu hur ofta transaktioner får hämtas. Försök igen senare. Anslutningen behöver inte förnyas.",
    "en": "The bank is temporarily limiting how often we can fetch transactions. Try again later. The connection does not need renewing.",
  },
  "BANK_THROTTLED": {
    "sv": "Banken är upptagen just nu. Försök igen om en stund.",
    "en": "The bank is busy right now. Try again in a moment.",
  },
}
"""The holds for a reader with no time to show, and the bank's short throttle, which is over in about a minute and is never
worded with one. The Swedish halves are the registry's own sentences (kept in step by test_sync_hold_message.py); the
English halves are the person's, since the registry's English is the agent's."""

_SYNC_HOLD_TIMED: Mapping[str, Callable[[float, float], dict[str, str]]] = {
  "BANK_SYNC_COOLDOWN": sync_cooldown_messages,
  "BANK_RATE_LIMITED": rate_limit_messages,
}


def sync_hold_message(code: Any, details: Any, locale: Literal["sv", "en"], now: float | None = None) -> str | None:
  """The person's sentence for a held-back sync as its error envelope carries it (code, details.next_allowed_at): with
  the time when the envelope names one and the hold is worded with one, without it otherwise. None for every other code."""
  untimed = SYNC_HOLD_UNTIMED.get(code) if isinstance(code, str) else None
  if untimed is None:
    return None
  timed = _SYNC_HOLD_TIMED.get(code)
  at = details.get("next_allowed_at") if isinstance(details, Mapping) else None
  until = js_date_ms(at) if isinstance(at, str) else None
  if timed is None or until is None:
    return untimed[locale]
  return timed(until, math.floor(time.time() * 1000) if now is None else now)[locale]
