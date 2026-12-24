"""Tax table lookup via Skatteverket's open data API (port of src/lib/salary/tax-tables.ts, ported early by
salary.api.01).

Primary source: Skatteverket's EntryScape rowstore API (no authentication). Emergency fallback: the bundled
api.salary.tax_tables_fallback, generated from Skatteverket's published TXT file, used only when the API is
unreachable. Per Skatteförfarandelagen the withholding must use the correct table/column for the employee's
folkbokföringskommun: there is no silent percentage fallback, a lookup neither source can serve raises.

Rates keep the TS's TaxTableRate shape (tableYear, tableNumber, columnNumber, incomeFrom, incomeTo, kind and
taxAmount or taxPercent), cached in-memory per year/table/column for an hour. Amounts are the TS's doubles.
"""

import asyncio
import json
import math
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlencode

from api.common import fetch as fetch_module
from api.common.abort import AbortSignal
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.money import js_math_round, to_double, whole_krona_percentage

log = create_logger("tax-tables")

TAX_TABLE_API = "https://skatteverket.entryscape.net/rowstore/dataset/88320397-5c32-4c16-ae79-d36d95b17b95"
KOMMUN_RATES_API = "https://skatteverket.entryscape.net/rowstore/dataset/c67b320b-ffee-4876-b073-dd9236cd2a99"

type TaxTableSource = Literal["api", "fallback"]
type TaxTableRate = dict[str, Any]

_CACHE_TTL_S = 60 * 60
_rate_cache: dict[str, tuple[list[TaxTableRate], TaxTableSource, float]] = {}

_OPEN_ENDED = 9999999


class TaxTableUnavailableError(Exception):
  """Tax table data is unavailable from both the API and the local fallback: payroll must fail loudly rather than
  silently under-withhold."""

  def __init__(self, message: str, context: dict[str, int]) -> None:
    super().__init__(message)
    self.message = message
    self.context = context
    self.name = "TaxTableUnavailableError"


def lookup_tax_amount(table_number: int, column: int, monthly_income: float, rates: list[TaxTableRate]) -> float:
  """The withholding from pre-loaded rates. Raises TaxTableUnavailableError when no rates match the table/column or
  the loaded brackets have a gap at the income: silent wrong withholding is worse than a loud failure."""
  rounded_income = js_math_round(monthly_income)
  matching = [r for r in rates if r["tableNumber"] == table_number and r["columnNumber"] == column]
  if not matching:
    raise TaxTableUnavailableError(
      f"No tax table rates found for table {table_number}, column {column}. Ensure fetchTaxTableRates succeeded before calling lookupTaxAmount.",
      {"year": rates[0]["tableYear"] if rates else 0, "tableNumber": table_number, "column": column},
    )
  matching.sort(key=lambda r: r["incomeFrom"])

  for rate in matching:
    if rounded_income >= rate["incomeFrom"] and rounded_income <= rate["incomeTo"]:
      return _tax_for_rate(rate, rounded_income)

  # Last-resort guard: with the open-ended top percent bracket loaded this is unreachable; reaching it means the
  # percent rows are missing and the clamp under-withholds, so it warns loudly.
  last = matching[-1]
  if rounded_income > last["incomeTo"]:
    log.warn(
      f"Income {_n(rounded_income)} exceeds all loaded brackets for table {table_number} col {column} "
      + f"(top bracket ends at {_n(last['incomeTo'])}): percent rows appear to be missing, clamping to last bracket"
    )
    return _tax_for_rate(last, rounded_income)

  # Inside no bracket above the first one's start: the loaded rates have a gap.
  if rounded_income > matching[0]["incomeFrom"]:
    raise TaxTableUnavailableError(
      f"Tax table {table_number} column {column} has no bracket covering income {_n(rounded_income)}: loaded rates contain a gap.",
      {"year": matching[0]["tableYear"], "tableNumber": table_number, "column": column},
    )

  # Below the first bracket: no withholding due.
  return 0


def _n(value: float) -> str:
  """A whole number as JS prints it in a template literal."""
  return str(int(value)) if math.isfinite(value) and float(value).is_integer() else repr(value)


def _tax_for_rate(rate: TaxTableRate, rounded_income: float) -> float:
  """A percent bracket applies its percent to the whole monthly income with öre dropped (skatteavdrag in whole
  kronor, SFF 2011:1261 22 kap. 1 §); an amount bracket is its amount."""
  if rate["kind"] == "percent":
    return math.floor((rounded_income * rate["taxPercent"]) / 100)
  return rate["taxAmount"]


def _fallback_rates(year: int, table_number: int, column: int) -> list[TaxTableRate] | None:
  """The bundled rows of a year/table/column, or None when absent. The fallback module (thousands of table rows) loads
  here, when the API has failed, rather than with every module that reaches this one."""
  from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLES

  year_tables = FALLBACK_TAX_TABLES.get(year)
  if not year_tables:
    return None
  rows = year_tables.get(table_number)
  if not rows:
    return None
  if column < 1 or column > 6:
    return None
  col = column + 1
  out: list[TaxTableRate] = []
  for row in rows:
    base = {"tableYear": year, "tableNumber": table_number, "columnNumber": column, "incomeFrom": row[0], "incomeTo": row[1] or _OPEN_ENDED}
    # A NaN column (a non-numeric ?column= on the lookup route) passed the range check in the TS too: row[NaN] is
    # undefined, and no rate ever matches the column.
    value = row[col] if isinstance(col, int) else None
    out.append({**base, "kind": "percent", "taxPercent": value} if row[8] == 1 else {**base, "kind": "amount", "taxAmount": value})
  return out


async def _get_json(url: str) -> tuple[bool, int, Any]:
  res = await fetch_module.fetch(url, {"headers": {"Accept": "application/json"}, "signal": AbortSignal.timeout(10000)})
  try:
    if not res.is_success:
      return False, res.status_code, None
    return True, res.status_code, json.loads(await res.aread())
  finally:
    await res.aclose()


async def _fetch_api_rows(year: int, table_number: int, antal_dgr: Literal["30B", "30%"]) -> list[dict[str, Any]]:
  """All rows of one table section ("30B" krona amounts, "30%" percent rows), following pagination. A failed or
  empty page fails the whole fetch, so the bundled fallback serves complete data instead of a gap."""

  def params(offset: int | None = None) -> str:
    values = {"år": str(year), "tabellnr": str(table_number), "antal dgr": antal_dgr, "_limit": "500"}
    if offset is not None:
      values["_offset"] = str(offset)
    return urlencode(values)

  ok, status, data = await _get_json(f"{TAX_TABLE_API}?{params()}")
  if not ok:
    raise RuntimeError(f"Skatteverket API returned {status}")
  all_results = list(data["results"])
  # `data.resultCount > 500`: a missing or non-numeric count compares false in JS, so only the first page is read.
  result_count = data.get("resultCount")
  if isinstance(result_count, int | float) and not isinstance(result_count, bool) and result_count > 500:
    offset = 500
    while offset < result_count:
      ok, status, page = await _get_json(f"{TAX_TABLE_API}?{params(offset)}")
      if not ok:
        raise RuntimeError(f"Skatteverket API returned {status} for page offset {offset}")
      if len(page["results"]) == 0:
        raise RuntimeError(f"Skatteverket API returned an empty page at offset {offset}")
      all_results += page["results"]
      offset += 500
  return all_results


_KOLUMN_VALUE = re.compile(r"^\d+(\.\d+)?$", re.ASCII)
_BOUNDARY = re.compile(r"^\d+$", re.ASCII)


def _api_rates(year: int, table_number: int, column: int, amount_rows: list[dict[str, Any]], percent_rows: list[dict[str, Any]]) -> list[TaxTableRate]:
  """The API rows as rates of the requested column. Values are parsed strictly: a malformed kolumn value or income
  boundary fails the fetch (so the fallback runs) rather than becoming 0 kr / 0 % or a corrupt bracket."""
  column_key = f"kolumn {column}"

  def kolumn_value(r: dict[str, Any]) -> float:
    raw = r.get(column_key)
    raw = "" if raw is None else raw
    cleaned = js_trim(raw).replace(",", ".", 1)
    if not _KOLUMN_VALUE.match(cleaned):
      raise RuntimeError(
        f'Skatteverket API returned unparsable {column_key} value "{raw}" for table {table_number} year {year} (income {r.get("inkomst fr.o.m.")})'
      )
    return float(cleaned)

  def boundary(raw: Any, allow_empty: bool) -> int:
    cleaned = js_trim("" if raw is None else raw)
    if cleaned == "":
      if allow_empty:
        return _OPEN_ENDED
      raise RuntimeError(f"Skatteverket API returned an empty income boundary for table {table_number} year {year}")
    if not _BOUNDARY.match(cleaned):
      raise RuntimeError(f'Skatteverket API returned malformed income boundary "{raw}" for table {table_number} year {year}')
    return int(cleaned)

  def base(r: dict[str, Any], allow_open_end: bool) -> dict[str, Any]:
    return {
      "tableYear": year,
      "tableNumber": table_number,
      "columnNumber": column,
      "incomeFrom": boundary(r.get("inkomst fr.o.m."), False),
      "incomeTo": boundary(r.get("inkomst t.o.m."), allow_open_end),
    }

  return [
    *({**base(r, False), "kind": "amount", "taxAmount": kolumn_value(r)} for r in amount_rows),
    *({**base(r, True), "kind": "percent", "taxPercent": kolumn_value(r)} for r in percent_rows),
  ]


@dataclass(frozen=True, slots=True)
class _ApiTaxTable:
  """Both sections of one table as the API returns them: every row carries all six columns."""

  amount_rows: list[dict[str, Any]]
  percent_rows: list[dict[str, Any]]


async def _fetch_api_table(year: int, table_number: int) -> _ApiTaxTable:
  """Both sections of a table: "30B" (krona amounts, incomes up to 80 000 kr) and "30%" (percent of the whole income,
  above). The krona rows alone would clamp high incomes to the last bracket and under-withhold."""
  # Promise.all: both sections are requested before either failure is seen.
  sections = await asyncio.gather(_fetch_api_rows(year, table_number, "30B"), _fetch_api_rows(year, table_number, "30%"), return_exceptions=True)
  for section in sections:
    if isinstance(section, BaseException):
      raise section
  amount_rows, percent_rows = cast(list[list[dict[str, Any]]], sections)
  if len(amount_rows) == 0 or len(percent_rows) == 0:
    raise RuntimeError(f"Skatteverket API returned no {'amount' if len(amount_rows) == 0 else 'percent'} rows for table {table_number} year {year}")
  return _ApiTaxTable(amount_rows, percent_rows)


async def fetch_tax_table_rates(
  year: int, table_number: int, column: int, load_api_table: Callable[[], Awaitable[_ApiTaxTable]] | None = None
) -> dict[str, Any]:
  """`{rates, source}` for one year/table/column. Any API failure falls back to the bundled data, and a year with
  neither raises TaxTableUnavailableError. Cached for an hour. A run that needs several columns of one table passes a
  shared `load_api_table`, so the table is fetched once; each column is still parsed, and falls back, on its own."""
  cache_key = f"{year}-{table_number}-{column}"
  cached = _rate_cache.get(cache_key)
  if cached is not None and time.monotonic() - cached[2] < _CACHE_TTL_S:
    return {"rates": cached[0], "source": cached[1]}

  try:
    log.info(f"Fetching tax table {table_number} col {column} for {year} from Skatteverket API")
    table = await (load_api_table() if load_api_table is not None else _fetch_api_table(year, table_number))
    rates = _api_rates(year, table_number, column, table.amount_rows, table.percent_rows)
    _rate_cache[cache_key] = (rates, "api", time.monotonic())
    log.info(f"Fetched {len(rates)} tax brackets for table {table_number} col {column} ({year})")
    return {"rates": rates, "source": "api"}
  except Exception as err:
    api_err = str(err) or "unknown"
    fallback = _fallback_rates(year, table_number, column)
    if fallback:
      log.warn(f"Skatteverket API unavailable ({api_err}): using bundled fallback for table {table_number} col {column} ({year})")
      _rate_cache[cache_key] = (fallback, "fallback", time.monotonic())
      return {"rates": fallback, "source": "fallback"}
    from api.salary.tax_tables_fallback import FALLBACK_TAX_TABLE_YEARS

    supported = ", ".join(str(y) for y in sorted(FALLBACK_TAX_TABLE_YEARS)) or "none"
    raise TaxTableUnavailableError(
      f"Kunde inte hämta skattetabell {table_number} kolumn {column} för {year} från Skatteverket "
      + f"({api_err}). Ingen lokal reservdata finns för året {year} (reservdata finns för: {supported}).",
      {"year": year, "tableNumber": table_number, "column": column},
    ) from err


async def fetch_all_tax_table_rates_for_run(year: int, table_numbers: list[int], columns: list[int]) -> dict[str, Any]:
  """Every rate a salary run needs: `{rates, source}` with source 'api', 'fallback' or 'mixed' (a partial outage).

  One API fetch per table, shared by every column of it, and the tables in parallel. The rates come in
  table-then-column order, and the first failure in that order is the one raised."""
  unique_columns = list(dict.fromkeys(columns))

  async def table_rates(table: int) -> list[dict[str, Any]]:
    api_table: asyncio.Task[_ApiTaxTable] | None = None

    def load_api_table() -> Awaitable[_ApiTaxTable]:
      nonlocal api_table
      if api_table is None:
        api_table = asyncio.create_task(_fetch_api_table(year, table))
      return api_table

    return [await fetch_tax_table_rates(year, table, column, load_api_table) for column in unique_columns]

  per_table = await asyncio.gather(*(table_rates(table) for table in dict.fromkeys(table_numbers)), return_exceptions=True)
  results: list[dict[str, Any]] = []
  for settled in per_table:
    if isinstance(settled, BaseException):
      raise settled
    results += settled
  sources = {result["source"] for result in results}
  return {
    "rates": [rate for result in results for rate in result["rates"]],
    "source": "mixed" if sources >= {"api", "fallback"} else "fallback" if "fallback" in sources else "api",
  }


async def fetch_kommun_tax_rates(year: int) -> list[dict[str, Any]]:
  """kommun -> tax table number from Skatteverket's open data API. The dataset has one row per församling, so it
  pages through all of them and keeps the first row per kommun."""
  page_size = 500
  max_rows = 5000
  by_kommun: dict[str, float] = {}
  offset = 0
  while offset < max_rows:
    query = urlencode({"år": str(year), "_limit": str(page_size), "_offset": str(offset)})
    ok, status, data = await _get_json(f"{KOMMUN_RATES_API}?{query}")
    if not ok:
      raise RuntimeError(f"Kommun rates API returned {status}")
    for r in data["results"]:
      kommun = _normalize_kommun_name(r["kommun"])
      rate = _parse_float(r["summa, exkl. kyrkoavgift"])
      if kommun and kommun not in by_kommun:
        by_kommun[kommun] = rate
    offset += len(data["results"])
    if len(data["results"]) < page_size:
      break
    result_count = data.get("resultCount")
    if isinstance(result_count, int | float) and not isinstance(result_count, bool) and offset >= result_count:
      break

  out = []
  for kommun, rate in by_kommun.items():
    # A fractional part of at most 50 öre picks the lower table, 51 öre or more the higher (32,50 -> 32, 32,51 ->
    # 33), compared in hundredths so float noise cannot decide the boundary.
    hundredths = js_math_round(rate * 100)
    table_number = math.floor(hundredths / 100) if math.fmod(hundredths, 100) <= 50 else math.ceil(hundredths / 100)
    out.append({"kommun": kommun, "totalRate": rate, "tableNumber": table_number})
  return out


_LEADING_FLOAT = re.compile(r"^[+-]?(?:\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)", re.ASCII)


def _parse_float(raw: Any) -> float:
  """parseFloat: the longest leading decimal literal of the trimmed string, NaN when there is none."""
  m = _LEADING_FLOAT.match(js_trim(str(raw)))
  return float(m.group(0)) if m else math.nan


def _normalize_kommun_name(raw: str) -> str:
  """Skatteverket's uppercase names in title case ("UPPLANDS VÄSBY" -> "Upplands Väsby"), separators kept and the
  "i"/"och" connectors lowercase."""
  lower_words = {"i", "och"}
  tokens = re.split(r"(\s+|-)", js_trim(raw).lower())
  out = []
  for token in tokens:
    if js_trim(token) == "" or token == "-" or token in lower_words:
      out.append(token)
    else:
      out.append(token[:1].upper() + token[1:])
  return "".join(out)


def calculate_jamkning_tax(monthly_income: float, jamkning_percentage: float) -> float:
  """Tax under jämkning (a custom percentage from Skatteverket's decision)."""
  return to_double(whole_krona_percentage(monthly_income, jamkning_percentage))


def calculate_sidoinkomst_tax(monthly_income: float) -> float:
  """Tax for sidoinkomst (flat 30 %)."""
  return to_double(whole_krona_percentage(monthly_income, 30))


def clear_tax_table_cache() -> None:
  _rate_cache.clear()
