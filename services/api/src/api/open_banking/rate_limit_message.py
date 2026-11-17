"""What a person or an agent is told when the bank rate-limits a consent (port of
src/extensions/general/enable-banking/lib/rate-limit-message.ts, ported early by banking.api.03). The cooldown itself
lives in sync_lease; this only words it.

The TS formatted the time with Intl.DateTimeFormat in Europe/Stockholm: `13:00` the same Stockholm day, otherwise the
day first (`21 sep. 08:00` in sv-SE, `21 Sept 08:00` in en-GB). Node's ICU month abbreviations are spelled out below;
docs/port/tools/parity/record_banking_rate_limit_message.py pins them against Accounted.
"""

import math
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo

_STOCKHOLM = ZoneInfo("Europe/Stockholm")
_SV_SHORT_MONTHS = ("jan.", "feb.", "mars", "apr.", "maj", "juni", "juli", "aug.", "sep.", "okt.", "nov.", "dec.")
_EN_GB_SHORT_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec")


def retry_after_seconds(until: float, now: float) -> int:
  return max(1, math.ceil((until - now) / 1000))


def _local(ms: float) -> datetime:
  return datetime.fromtimestamp(ms / 1000, UTC).astimezone(_STOCKHOLM)


def _stockholm_clock(at: float, now: float, locale: Literal["sv-SE", "en-GB"]) -> str:
  """'13:00' the same Stockholm day, otherwise the day first: '21 sep. 08:00'."""
  local = _local(at)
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
