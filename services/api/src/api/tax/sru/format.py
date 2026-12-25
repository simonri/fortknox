"""Field formatters shared by the SRU generators (INK2 and NE-bilaga). Port of src/lib/reports/sru/format.ts, ported early by
tax.api.01. SRU is a Skatteverket line format: dates are YYYYMMDD, times HHMMSS, amounts are hela kronor with the öre
truncated and no separators."""

from datetime import datetime
from zoneinfo import ZoneInfo

from api.common.dates import today_iso_stockholm
from api.money import Number, truncate_to_whole_kronor

_STOCKHOLM = ZoneInfo("Europe/Stockholm")


def sru_date(at: datetime) -> str:
  """YYYYMMDD, the Swedish calendar day: the files are stamped on the user's clock."""
  return today_iso_stockholm(at).replace("-", "")


def sru_time(at: datetime) -> str:
  """HHMMSS, on the same clock as sru_date."""
  return at.astimezone(_STOCKHOLM).strftime("%H%M%S")


def sru_amount(amount: Number) -> str:
  """Hela kronor, no decimals or thousands separators, öre truncated."""
  return str(int(truncate_to_whole_kronor(amount)))
