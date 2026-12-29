"""Moments the way a Swedish reader says them, in Stockholm time (port of src/lib/signing/format.ts): the mail, the signer's page and
the signed copy's evidence page say the same."""

from datetime import UTC, datetime
from typing import Final
from zoneinfo import ZoneInfo

from api.common.pdf.number_text import js_date_parse_ms
from api.common.swedish_months import SWEDISH_MONTH_NAMES

_STOCKHOLM: Final = ZoneInfo("Europe/Stockholm")
# Intl's sv-SE short months, without their full stop.
_SHORT_MONTHS: Final = ("jan", "feb", "mars", "apr", "maj", "juni", "juli", "aug", "sep", "okt", "nov", "dec")


def _stockholm(iso: str) -> datetime:
  ms = js_date_parse_ms(iso)
  if ms is None:
    # Intl.DateTimeFormat#format throws on an Invalid Date.
    raise ValueError("Invalid time value")
  return datetime.fromtimestamp(ms / 1000, UTC).astimezone(_STOCKHOLM)


def format_signing_moment(iso: str) -> str:
  """17 oktober 2026 kl. 14:05"""
  at = _stockholm(iso)
  return f"{at.day} {SWEDISH_MONTH_NAMES[at.month - 1]} {at.year} kl. {at:%H:%M}"


def stockholm_day(iso: str) -> str:
  """The Stockholm calendar day of an instant: 2026-10-24."""
  return _stockholm(iso).date().isoformat()


def format_signing_short_moment(iso: str) -> str:
  """29 okt 2026, 09:21"""
  at = _stockholm(iso)
  return f"{at.day} {_SHORT_MONTHS[at.month - 1]} {at.year}, {at:%H:%M}"
