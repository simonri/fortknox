"""ECB euro reference rates (port of src/lib/currency/ecb.ts, ledger.api.09), for the one place the law names them: the
OSS declaration (unionsordningen) is made out in euro, and an amount in another currency is converted at the rate the
European Central Bank publishes for the last day of the period, or, when it publishes none that day, on its next day
of publication (VAT Directive art. 369h(2); Skatteverket, "Deklarera och betala moms i One Stop Shop").

Bookkeeping rates stay Riksbanken's (riksbanken.py). This module answers one question: how many units of a currency
one euro was on a given day.
"""

import math
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from api.common import fetch as fetch_module
from api.common.fetch import FetchInit
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.js_number import js_parse_float
from api.common.logger import create_logger
from api.common.zod import compile_js_regex, js_trim
from api.money import from_double

log = create_logger("ecb")

ECB_EXR_URL = "https://data-api.ecb.europa.eu/service/data/EXR"

# How far past the date the next publication is looked for. The longest gap in the TARGET calendar is Good Friday to
# Easter Monday plus a weekend.
LOOKAHEAD_DAYS = 10

# Never a cache: a day with no rate yet must not stay cached as "none".
ECB_REQUEST: FetchInit = {"headers": {"Accept": "text/csv"}}

_ISO_DATE = compile_js_regex(ISO_DATE_RE)
_CURRENCY_CODE = compile_js_regex(r"^[A-Z]{3}$")


@dataclass(frozen=True, slots=True)
class EcbEuroRate:
  currency: str
  # Units of `currency` per one euro.
  rate: Decimal
  # The day the ECB published the rate: the date asked for, or its next day of publication.
  date: str


@dataclass(frozen=True, slots=True)
class EcbRateLookup:
  """`rate` is None when the ECB has published nothing for the currency on or after the date yet (a period not over,
  a currency it does not quote). `ok=False` means the ECB could not be reached: a temporary state."""

  ok: bool
  rate: EcbEuroRate | None = None


# Settled answers only: a published rate never changes.
_settled: dict[str, EcbEuroRate] = {}


def _shift_day(day: str, days: int) -> str:
  return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def _is_iso_date(value: str | None) -> bool:
  return _ISO_DATE.search(value or "") is not None


def parse_ecb_csv(csv: str, currency: str, on_or_after: str) -> EcbEuroRate | None:
  """The first observation on or after `on_or_after` in an ECB csvdata answer (detail=dataonly:
  KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE). Columns are found by header name."""
  lines = [line for line in csv.replace("\r\n", "\n").split("\n") if js_trim(line) != ""]
  if len(lines) < 2:
    return None
  header = lines[0].split(",")
  if "TIME_PERIOD" not in header or "OBS_VALUE" not in header:
    return None
  date_col = header.index("TIME_PERIOD")
  value_col = header.index("OBS_VALUE")

  first: EcbEuroRate | None = None
  for line in lines[1:]:
    cells = line.split(",")
    day = cells[date_col] if date_col < len(cells) else None
    rate = js_parse_float(cells[value_col]) if value_col < len(cells) else math.nan
    if day is None or not _is_iso_date(day) or not math.isfinite(rate) or rate <= 0:
      continue
    if day < on_or_after:
      continue
    if first is None or day < first.date:
      first = EcbEuroRate(currency=currency, rate=from_double(rate), date=day)
  return first


def reset_ecb_rates_for_tests() -> None:
  """Clears the settled-rate memo."""
  _settled.clear()


async def fetch_ecb_euro_rate(currency: str, day: str) -> EcbRateLookup:
  """The ECB euro reference rate for `currency` on `day`, or on the ECB's next day of publication after it. Euro
  itself is 1."""
  code = currency.upper()
  if code == "EUR":
    return EcbRateLookup(ok=True, rate=EcbEuroRate(currency=code, rate=Decimal(1), date=day))
  if _CURRENCY_CODE.search(code) is None or not _is_iso_date(day):
    return EcbRateLookup(ok=True, rate=None)

  key = f"{code}:{day}"
  memo = _settled.get(key)
  if memo is not None:
    return EcbRateLookup(ok=True, rate=memo)

  url = f"{ECB_EXR_URL}/D.{code}.EUR.SP00.A?startPeriod={day}&endPeriod={_shift_day(day, LOOKAHEAD_DAYS)}&detail=dataonly&format=csvdata"
  try:
    response = await fetch_module.fetch(url, ECB_REQUEST)
  except Exception as error:
    log.warn("ECB rate request failed", {"currency": code, "date": day, "reason": str(error)})
    return EcbRateLookup(ok=False)
  try:
    # 404: no series or no observation in the range. An answer, not a failure.
    if response.status_code == 404:
      return EcbRateLookup(ok=True, rate=None)
    if not response.is_success:
      log.warn("ECB rate request refused", {"currency": code, "date": day, "status": response.status_code})
      return EcbRateLookup(ok=False)
    rate = parse_ecb_csv((await response.aread()).decode(errors="replace"), code, day)
  finally:
    await response.aclose()
  if rate is not None:
    _settled[key] = rate
  return EcbRateLookup(ok=True, rate=rate)
