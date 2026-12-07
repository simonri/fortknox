"""Re-record the tenancy.api.03 parity fixtures from Accounted (PLAN §6.2): the company date, fiscal-period and format
helpers that api.companies.company_helpers ports.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy_company.py       # writes the *.expected.json.gz files

| Fixture (under tenancy/)                       | TS                                                          | Python (api.companies.company_helpers) |
| ---------------------------------------------- | ----------------------------------------------------------- | -------------------------------------- |
| current_fiscal_year_start.expected.json.gz     | src/lib/company/fiscal-year.ts#getCurrentFiscalYearStart    | get_current_fiscal_year_start          |
| previous_fiscal_year_start.expected.json.gz    | src/lib/company/fiscal-year.ts#getPreviousFiscalYearStart   | get_previous_fiscal_year_start         |
| days_between.expected.json.gz                  | src/lib/company/fiscal-year.ts#daysBetween                  | days_between                           |
| derive_first_year_defaults.expected.json.gz    | src/lib/company/first-year-defaults.ts#deriveFirstYearDefaults | derive_first_year_defaults          |
| parse_start_month_day.expected.json.gz         | src/lib/company/first-year-defaults.ts#parseStartMonthDay   | parse_start_month_day                  |
| format_iban_groups.expected.json.gz            | src/lib/company/connection-iban.ts#formatIbanGroups         | format_iban_groups                     |
| unique_connection_iban.expected.json.gz        | src/lib/company/connection-iban.ts#uniqueConnectionIban     | unique_connection_iban                 |
| compute_fiscal_period.expected.json.gz         | src/lib/company/compute-fiscal-period.ts#computeFiscalPeriod (1) | compute_fiscal_period |

(1) through company_oracle.ts#computeFiscalPeriodAt, with the clock frozen.

Every clock argument is passed explicitly (`today`, `now`, `to`), and computeFiscalPeriod runs under a frozen clock,
so a re-record against the same Accounted commit reproduces the files byte for byte. The inputs are seeded.
"""

import json
import math
import random
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
SEED = 20261117
UNDEFINED = {"$undefined": True}
DAY_MS = 24 * 60 * 60 * 1000
MONTH_MS = 1000 * 60 * 60 * 24 * 30.44
# The form codes of src/lib/company/entity-type.ts ENTITY_TYPES, plus values that are not a form.
FORMS: list[object] = ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening", "handelsbolag", "", "AKTIEBOLAG", None, UNDEFINED]


def encode(x: object) -> object:
  if isinstance(x, float):
    if math.isnan(x):
      return {"$num": "NaN"}
    if math.isinf(x):
      return {"$num": "Infinity" if x > 0 else "-Infinity"}
    if x == 0:
      return {"$num": "-0" if math.copysign(1, x) < 0 else "0"}
  if isinstance(x, list):
    return [encode(v) for v in x]
  if isinstance(x, dict):
    return {k: encode(v) for k, v in x.items()}
  return x


def js_date(d: datetime) -> dict[str, str]:
  return {"$date": d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")}


def random_instant(rng: random.Random, lo: int = 1970, hi: int = 2100) -> datetime:
  start = datetime(lo, 1, 1, tzinfo=UTC)
  span = (datetime(hi, 1, 1, tzinfo=UTC) - start).days
  return start + timedelta(days=rng.randint(0, span), milliseconds=rng.randint(0, DAY_MS - 1))


def settings(rng: random.Random) -> object:
  pick = rng.random()
  if pick < 0.04:
    return None
  if pick < 0.08:
    return UNDEFINED
  out: dict[str, object] = {}
  month = rng.choice([*range(1, 13), *range(1, 13), 0, None, UNDEFINED, 13, -1, 100])
  if month is not UNDEFINED:
    out["fiscal_year_start_month"] = month
  form = rng.choice(FORMS)
  if form is not UNDEFINED:
    out["entity_type"] = form
  return out


def fiscal_year_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  # Every start month against the last and first instant of every month of a year.
  for month in [*range(14), None]:
    for form in ("aktiebolag", "enskild_firma"):
      for m in range(1, 13):
        first = datetime(2026, m, 1, tzinfo=UTC)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(milliseconds=1)
        out.append([{"fiscal_year_start_month": month, "entity_type": form}, js_date(first)])
        out.append([{"fiscal_year_start_month": month, "entity_type": form}, js_date(last)])
  for d in (datetime(1, 1, 1, tzinfo=UTC), datetime(999, 6, 15, tzinfo=UTC), datetime(9999, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)):
    out.append([{"fiscal_year_start_month": 7, "entity_type": "aktiebolag"}, js_date(d)])
  while len(out) < n:
    out.append([settings(rng), js_date(random_instant(rng, 1900, 2200))])
  return out


def day_string(d: datetime) -> str:
  return d.date().isoformat()


def days_between_cases(rng: random.Random, n: int) -> list[list[object]]:
  base = datetime(2026, 1, 1, tzinfo=UTC)
  out: list[list[object]] = [
    ["2026-01-01", "2026-01-01"],
    ["2026-01-01", "2026-01-02"],
    ["2026-01-02", "2026-01-01"],
    ["2024-02-28", "2024-03-01"],
    ["2025-12-31", "2026-12-31"],
    ["0001-01-01", "9999-12-31"],
    ["2026-01-01", js_date(base)],
    ["2026-01-01", js_date(base + timedelta(milliseconds=1))],
    ["2026-01-01", js_date(base + timedelta(days=1))],
    ["2026-01-01", js_date(base + timedelta(days=1, milliseconds=1))],
    ["2026-01-01", js_date(base - timedelta(milliseconds=1))],
    [js_date(base), "2026-03-01"],
    [js_date(base + timedelta(hours=23, minutes=59)), "2026-01-02"],
  ]
  # Two instants with the same millisecond fraction a whole number of days apart: the quotient is exact in JS.
  for _ in range(400):
    a = random_instant(rng)
    out.append([js_date(a), js_date(a + timedelta(days=rng.randint(0, 20_000)))])
  while len(out) < n:
    a = random_instant(rng, 1900, 2200)
    b = a + timedelta(days=rng.randint(-400, 4000), milliseconds=rng.choice([0, 0, 1, -1, rng.randint(-DAY_MS, DAY_MS)]))
    pick = rng.random()
    if pick < 0.4:
      out.append([day_string(a), day_string(b)])
    elif pick < 0.6:
      out.append([day_string(a), js_date(b)])
    elif pick < 0.8:
      out.append([js_date(a), day_string(b)])
    else:
      out.append([js_date(a), js_date(b)])
  return out


def first_year_cases(rng: random.Random, n: int) -> list[list[object]]:
  now = 1_784_851_200_000.0  # 2026-07-24T00:00:00Z
  opts_choices: list[object] = [UNDEFINED, {}, {"noClosedPeriod": True}, {"noClosedPeriod": False}, {"noClosedPeriod": UNDEFINED}]
  out: list[list[object]] = []
  specials: list[object] = [None, UNDEFINED, 0.0, -0.0, math.nan, math.inf, -math.inf, 1.0, -1.0, 0.5, -0.5]
  # The JS Date range edges, and Python's datetime range edges (years 1 and 9999).
  specials += [8.64e15, 8.64e15 + 1, -8.64e15, -8.64e15 - 1, 8.64e15 - 0.5]
  specials += [253402300800000.0, 253402300799999.0, -62135596800000.0, -62135596800001.0]
  for reg in specials:
    for opts in opts_choices:
      out.append([reg, now, opts])
  # Right at the 12- and 18-month boundary, with fractional milliseconds TimeClip truncates.
  for window in (12, 18):
    edge = now - window * MONTH_MS
    for delta in (-2, -1, -0.75, -0.5, -0.25, 0, 0.25, 0.5, 0.75, 1, 2, 1000, -1000):
      for opts in ({"noClosedPeriod": window == 18}, UNDEFINED):
        out.append([edge + delta, now, opts])
        out.append([math.floor(edge) + delta, now, opts])
        out.append([math.ceil(edge) + delta, now, opts])
  for reg_ms in (now, now + 1, now + DAY_MS * 400):
    out.append([reg_ms, now, UNDEFINED])
  out.append([now, math.nan, UNDEFINED])
  while len(out) < n:
    now_i = random_instant(rng, 2000, 2100)
    now_ms = now_i.timestamp() * 1000
    pick = rng.random()
    if pick < 0.6:
      reg_ms = now_ms - rng.uniform(-2, 24) * MONTH_MS
    elif pick < 0.8:
      reg_ms = float(math.floor(now_ms - rng.uniform(0, 20) * MONTH_MS))
    else:
      reg_ms = (random_instant(rng, 1900, 2200).timestamp() * 1000) + rng.random()
    out.append([reg_ms, now_ms if rng.random() < 0.7 else now_ms + rng.random(), rng.choice(opts_choices)])
  return out


def start_month_day_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    [v]
    for v in [
      None,
      UNDEFINED,
      "",
      "07-01",
      "7-1",
      "01-01",
      "12-31",
      "13-01",
      "00-01",
      "0-1",
      "1-1",
      "001-01",
      "07-001",
      "07",
      "07-",
      "-01",
      " 07-01",
      "07-01 ",
      "07-01\n",
      "\n07-01",
      "07-01\r",
      "07/01",
      "07-01-2026",
      "０７-01",
      "07-０１",
      "٠٧-01",
      "7-31",
      "09-30",
      "10-15",
      "11-5",
      "+1-01",
      "1e1-01",
      "0x1-01",
      "99-99",
      "12-1\u2028",
    ]
  ]
  while len(out) < n:
    month = rng.randint(0, 14)
    day = rng.randint(0, 32)
    m = str(month) if rng.random() < 0.3 else f"{month:02d}"
    dd = str(day) if rng.random() < 0.3 else f"{day:02d}"
    out.append([f"{m}-{dd}"])
  return out


def iban(rng: random.Random, country: str = "SE") -> str:
  digits = "".join(str(rng.randint(0, 9)) for _ in range(22))
  return f"{country}{digits}"


def spaced(rng: random.Random, value: str) -> str:
  pick = rng.random()
  if pick < 0.3:
    return value
  if pick < 0.6:
    return " ".join(value[i : i + 4] for i in range(0, len(value), 4))
  if pick < 0.8:
    return value.lower()
  return "".join(c + (rng.choice([" ", "\t", "\u00a0", "\n", ""]) if rng.random() < 0.2 else "") for c in value)


def iban_group_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [
    [v]
    for v in [
      "",
      "S",
      "SE12",
      "SE123",
      "SE4550000000058398257466",
      "SE45 5000 0000 0583 9825 7466",
      "DE89370400440532013000",
      "GB29NWBK60161331926819",
      "SE45\n5000000005839825\n7466",
      "SE455000\u20280000058398257466",
      "abcd\refgh",
      " SE45 ",
      "\tSE45",
      "SE4550000000058398257466\n",
      "😀SE455000",
      "SE45😀5000",
      "SE4😀55",
      "ABC😀😀D",
      "\ud83d",
      "ÅÄÖ123456789",
      "\u00a0\u00a0\u00a0\u00a0x",
      "SE45  5000",
    ]
  ]
  while len(out) < n:
    value = spaced(rng, iban(rng, rng.choice(["SE", "NO", "DE", "FI"])))
    out.append([value[: rng.randint(0, len(value))] if rng.random() < 0.2 else value])
  return out


def unique_iban_cases(rng: random.Random, n: int) -> list[list[object]]:
  a = "SE4550000000058398257466"
  b = "SE3550000000054910000003"
  out: list[list[object]] = [
    [None],
    [UNDEFINED],
    ["rows"],
    [{"iban": a}],
    [5],
    [[]],
    [[None]],
    [[5, "x", True]],
    [[[a]]],
    [[{"iban": a}]],
    [[{"iban": a}, {"iban": a}]],
    [[{"iban": a}, {"iban": b}]],
    [[{"iban": a}, {"iban": "SE45 5000 0000 0583 9825 7466"}]],
    [[{"iban": a.lower()}]],
    [[{"iban": None}, {"iban": a}]],
    [[{"iban": 123}, {"iban": a}]],
    [[{"iban": "bogus"}, {"iban": a}]],
    [[{"iban": "SE12"}]],
    [[{"iban": "SE45ABCDEFGHIJK"}]],
    [[{"iban": "SE45ABCDEFGHIJ"}]],
    [[{"iban": "SE45" + "A" * 30}]],
    [[{"iban": "SE45" + "A" * 31}]],
    [[{"iban": "se45 abcd efgh ijk"}]],
    [[{"iban": "SE45\u00a0ABCDEFGHIJK"}]],
    [[{"iban": "SE45\u2028ABCDEFGHIJK"}]],
    [[{"iban": "SE45\ufeffABCDEFGHIJK"}]],
    [[{"iban": "SE45\u200bABCDEFGHIJK"}]],
    [[{"iban": "SE45ßBCDEFGHIJK"}]],
    [[{"iban": "SE45ﬀBCDEFGHIJK"}]],
    [[{"iban": "SE45ıBCDEFGHIJK"}]],
    [[{"iban": "SE45ABCDEFGHIJK\n"}]],
    [[{"iban": "SE٤٥ABCDEFGHIJK"}]],
    [[{"iban": a}, {"iban": b}, {"iban": a}]],
    [[{"iban": b}, {"iban": "bogus"}, {"iban": b}]],
    [[{"nope": a}]],
    [[{"iban": [a]}]],
    [[{"iban": {"$undefined": True}}, {"iban": a}]],
  ]
  pool = [iban(rng) for _ in range(6)]
  while len(out) < n:
    rows: list[object] = []
    for _ in range(rng.randint(0, 6)):
      pick = rng.random()
      if pick < 0.75:
        rows.append({"iban": spaced(rng, rng.choice(pool[: rng.randint(1, 3)]))})
      elif pick < 0.85:
        rows.append({"iban": rng.choice([None, 42, "", "SE", "xx" * 9])})
      else:
        rows.append(rng.choice([None, 7, "row", [], {}]))
    out.append([rows])
  return out


def fiscal_period_cases(rng: random.Random, n: int) -> list[list[object]]:
  nows = ["2026-07-24T12:00:00.000Z", "2023-03-15T00:00:00.000Z", "2024-12-31T23:59:59.999Z", "2027-01-01T00:00:00.000Z", "2099-06-01T08:00:00.000Z"]
  out: list[list[object]] = []
  for now in nows:
    for month in [*range(14), None]:
      for form in ("aktiebolag", "enskild_firma", "ekonomisk_forening", None):
        out.append([now, {"fiscal_year_start_month": month, "entity_type": form}])
    out.append([now, {}])
  first_years = [
    ("2026-03-15", "2026-12-31"),
    ("2026-03-01", "2027-06-30"),
    ("2026-01-01", "2027-06-30"),
    ("2026-01-01", "2027-07-31"),
    ("2025-07-01", "2026-12-31"),
    ("2026-05-01", "2026-04-30"),
    ("2026-05-01", "2026-05-01"),
    ("2026-02-01", "2026-02-28"),
    ("2026-02-01", "2026-02-27"),
    ("2024-02-01", "2024-02-29"),
    ("2026-12-01", "2027-12-31"),
    ("2026-12-15", "2028-05-31"),
  ]
  for now in nows[:2]:
    for start, end in first_years:
      for flag in (True, False, UNDEFINED, 1, 0, "yes"):
        s: dict[str, object] = {"first_year_start": start, "first_year_end": end, "fiscal_year_start_month": 7, "entity_type": "aktiebolag"}
        if flag is not UNDEFINED:
          s["is_first_fiscal_year"] = flag
        out.append([now, s])
      out.append([now, {"is_first_fiscal_year": True, "first_year_start": start, "fiscal_year_start_month": 4, "entity_type": "aktiebolag"}])
      out.append([now, {"is_first_fiscal_year": True, "first_year_end": end, "fiscal_year_start_month": 4, "entity_type": "enskild_firma"}])
      out.append([now, {"is_first_fiscal_year": True, "first_year_start": "", "first_year_end": end, "fiscal_year_start_month": 2}])
  while len(out) < n:
    now = js_date(random_instant(rng, 2000, 2100))["$date"]
    if rng.random() < 0.5:
      out.append([now, {"fiscal_year_start_month": rng.randint(1, 12), "entity_type": rng.choice(FORMS[:4])}])
    else:
      start = random_instant(rng, 2020, 2030).date().replace(day=rng.choice([1, 1, 1, rng.randint(2, 28)]))
      end_first = (start + timedelta(days=rng.randint(-40, 620))).replace(day=1)
      end = (end_first + timedelta(days=32)).replace(day=1) - timedelta(days=rng.choice([1, 1, 1, 2]))
      out.append([now, {"is_first_fiscal_year": True, "first_year_start": start.isoformat(), "first_year_end": end.isoformat(), "entity_type": "aktiebolag"}])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  TENANCY.mkdir(exist_ok=True)
  fiscal = "src/lib/company/fiscal-year.ts"
  first = "src/lib/company/first-year-defaults.ts"
  iban_ts = "src/lib/company/connection-iban.ts"
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    fy = fiscal_year_cases(rng, 5_000)
    record(fiscal, "getCurrentFiscalYearStart", fy, TENANCY / "current_fiscal_year_start.expected.json.gz", t)
    record(fiscal, "getPreviousFiscalYearStart", fy, TENANCY / "previous_fiscal_year_start.expected.json.gz", t)
    record(fiscal, "daysBetween", days_between_cases(rng, 10_000), TENANCY / "days_between.expected.json.gz", t)
    record(first, "deriveFirstYearDefaults", first_year_cases(rng, 10_000), TENANCY / "derive_first_year_defaults.expected.json.gz", t)
    record(first, "parseStartMonthDay", start_month_day_cases(rng, 2_000), TENANCY / "parse_start_month_day.expected.json.gz", t)
    record(iban_ts, "formatIbanGroups", iban_group_cases(rng, 3_000), TENANCY / "format_iban_groups.expected.json.gz", t)
    record(iban_ts, "uniqueConnectionIban", unique_iban_cases(rng, 3_000), TENANCY / "unique_connection_iban.expected.json.gz", t)
    record("parity:company_oracle.ts", "computeFiscalPeriodAt", fiscal_period_cases(rng, 3_000), TENANCY / "compute_fiscal_period.expected.json.gz", t)


if __name__ == "__main__":
  main()
