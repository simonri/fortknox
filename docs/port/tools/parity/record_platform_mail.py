"""Re-record the platform.api.03 parity fixtures from Accounted (PLAN §6.2): the Intl number and date formatters the
mail templates print with, the domain normalization and the Buffer base64 decoding of the webhook check, and the
UTC date helpers.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_mail.py         # writes the *.expected.json.gz files

| Fixture                                       | TS                                                 | Python                                      |
| --------------------------------------------- | -------------------------------------------------- | ------------------------------------------- |
| platform/format_currency.expected.json.gz     | src/lib/utils.ts#formatCurrency                    | api.common.format.format_currency           |
| platform/intl_decimal.expected.json.gz        | parity:idioms.ts#intlDecimal                       | api.common.format.intl_decimal              |
| platform/format_date.expected.json.gz         | src/lib/utils.ts#formatDate                        | api.common.format.format_date               |
| platform/domain_to_ascii.expected.json.gz     | parity:idioms.ts#domainToAscii                     | api.common.whatwg_url.domain_to_ascii       |
| platform/normalize_domain_name.expected...    | src/lib/email/domain-name.ts#normalizeDomainName   | api.mailer.domain_name.normalize_domain_... |
| platform/base64_decode.expected.json.gz       | parity:idioms.ts#base64DecodeHex                   | api.mailer.standard_webhook.node_base64_... |
| platform/add_days_iso.expected.json.gz        | src/lib/dates/iso.ts#addDaysIso                    | api.common.dates.add_days_iso               |
| platform/days_between_iso.expected.json.gz    | src/lib/dates/iso.ts#daysBetweenIso                | api.common.dates.days_between_iso           |

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import math
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"
SEED = 20261203


def encode(x: object) -> object:
  if isinstance(x, float):
    if math.isnan(x):
      return {"$num": "NaN"}
    if math.isinf(x):
      return {"$num": "Infinity" if x > 0 else "-Infinity"}
    if x == 0:
      return {"$num": "-0" if math.copysign(1, x) < 0 else "0"}
  if isinstance(x, dict):
    return {k: encode(v) for k, v in x.items()}
  return x


def amounts(rng: random.Random, n: int) -> list[float]:
  out = [0.0, -0.0, math.nan, math.inf, -math.inf, 0.005, 0.015, 0.025, 1.005, 2.675, 1.115, 123456789.125, -0.001, -0.004, -0.005]
  out += [1e21, 1e22, 1.5e21, 9.999e20, 1e-7, 5e-324, 1.7976931348623157e308, 999.995, 999999.995, 0.1 + 0.2, 1 / 3]
  for k in range(0, 22):
    out += [10.0**k, -(10.0**k), 10.0**k - 0.005, 10.0**k + 0.125]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.4:
      out.append(rng.randint(-10**9, 10**9) / 100)  # öre amounts
    elif pick < 0.6:
      out.append(rng.randint(-10**7, 10**7) / 1000 + 0.0005 * rng.choice([1, -1]))  # half-way at the 3rd decimal
    elif pick < 0.8:
      out.append(math.copysign(10 ** rng.uniform(-8, 22), rng.random() - 0.5))
    else:
      out.append(rng.uniform(-1e6, 1e6))
  return out


CURRENCY_CODES = ["SEK", "EUR", "USD", "GBP", "NOK", "DKK", "CHF", "JPY", "ISK", "CAD", "BRL", "XOF", "KWD", "sek", "eur", "Usd", "XYZ", "ABC"]
BAD_CODES = ["&#107;&#114;", "kr", "SEKK", "", "12", "S E", "€"]


def currency_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for x in amounts(rng, n):
    pick = rng.random()
    if pick < 0.6:
      out.append([x, rng.choice(CURRENCY_CODES)])
    elif pick < 0.7:
      out.append([x, rng.choice(BAD_CODES)])
    elif pick < 0.8:
      out.append([x, None])
    else:
      lo = rng.randint(0, 3)
      out.append([x, rng.choice(CURRENCY_CODES), {"minimumFractionDigits": lo, "maximumFractionDigits": rng.randint(lo, 4)}])
  return out


def decimal_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for x in amounts(rng, n):
    locale = rng.choice(["sv-SE", "en-US"])
    lo, hi = rng.choice([(2, 2), (0, 2), (0, 2), (0, 0), (1, 3)])
    out.append([locale, lo, hi, x])
  # The reminder's interest rate: (rate * 100).toLocaleString('sv-SE', {0, 2}).
  for rate in [0.105, 0.08, 0.0825, 0.12345, 0.1, 0.07, 0.115, 0.0, 0.33333]:
    out.append(["sv-SE", 0, 2, rate * 100])
  return out


def date_strings(rng: random.Random, n: int) -> list[str]:
  out = [
    "2026-01-15", "2024-02-29", "2023-02-29", "2026-13-01", "2026-00-10", "2026-04-31", "202403-02-05", "", "abc",
    "2026-07-01T00:00:00Z", "2026-06-30T22:30:00Z", "2026-06-30T23:30:00+02:00", "2026-06-30T23:30:00-02:00",
    "2026-06-30T23:30:00.123Z", "2026-06-30 12:00", "2026-06-30T24:00", "2026-06-30T25:00", "2026-06-30T12",
    "2026-06-30T1230", "2026-06-30T12:30:45,5", "20260630", "2026-06", "2026", "2026-W01", "2026-W53-7",
    "2026-001", "2024-366", "2026-366", "+002026-06-30", "-000001-01-01", "0000-01-01", "9999-12-31",
    "2026-06-30T12:00:00+0530", "2026-06-30T12:00:00+05", "2026-06-30T12:00:00+24:00", "2026-6-3", " 2026-06-30",
    "2026-06-30T", "2026-06-30Z", "2026-06-30T12:00:60", "2026-06-30T12:60", "2026-12-31T23:59:59.999-00:30",
  ]
  while len(out) < n:
    y = rng.choice([rng.randint(1900, 2100), rng.randint(0, 9999)])
    m = rng.randint(0, 13)
    d = rng.randint(0, 32)
    base = f"{y:04d}-{m:02d}-{d:02d}"
    pick = rng.random()
    if pick < 0.5:
      out.append(base)
    elif pick < 0.85:
      zone = rng.choice(["Z", "+01:00", "-05:00", "+14:00", "", "+0200"])
      out.append(f"{base}T{rng.randint(0, 24):02d}:{rng.randint(0, 60):02d}:{rng.randint(0, 59):02d}{zone}")
    else:
      out.append(base.replace("-", "") if rng.random() < 0.5 else base[: rng.randint(0, len(base))])
  # Appended after the seeded loop so the rng draws (and every later fixture) stay as they were: non-ASCII digits,
  # which Python's \d and int() read and date-fns does not, and line terminators, which Python's `$` and `.` treat
  # differently.
  return out + [
    "２０２６-01-01", "٢٠٢٦-01-01", "2026-01-01T１２:00", "2026-01-0１", "2026-0１-01", "2026-01-01T12:00:00+0１:00",
    "2026-01-01\n", "2026-01-01T12:00\n", "2026-01-01T12:00Z\n", "2026-01-01T12:00+01:00\n", "2026\n", "2026-01-01\u2028",
  ]


def domains(rng: random.Random, n: int) -> list[str]:
  out = [
    "a.com:80", "a.com#x", "a\\b.com", "a b.com", "192.168.0.1", "0x7f.1", "a.0x10", "xn--a.com", "ex%41mple.com",
    "blåbär.se", "BLÅBÄR.SE", "a..b.com", "", ".", "a.com.", "Ab.COM", "[::1]", "[1:0:0:0:0:0:0:1]", "[0:0:1:0:0:1:0:0]",
    "a_b.com", "foo.09", "a.1e", "Faktura.HansBolag.SE.", "https://hansbolag.se/kontakt?x=1", "faktura@hansbolag.se",
    "nodots", "   ", "-bad.se", "bad-.se", "a.b", "xn--$.com", "ß.de", "ﬁ.com", "faß.de", "xn--zca.de", "ab--c.se",
    "münchen.de", "日本.jp", "a‍b.com", "a­b.com", "ftp://x.y.se", "mailto:x@y.se", "x@y@z.se", "a.com/../b",
    "http://user:pw@host.se:8080/p", "%zz.se", "a%2Eb.se", "1.2.3.4.5", "256.1.1.1", "0.0.0.0", "example.123",
  ]
  pool = list("abcdefghijklmnopqrstuvwxyz0123456789-._@/:?#%åäöüßABC ")
  while len(out) < n:
    out.append("".join(rng.choice(pool) for _ in range(rng.randint(0, 24))))
  return out


def base64_inputs(rng: random.Random, n: int) -> list[str]:
  out = ["aGVsbG8=", "aGVsbG8", "aGVs bG8", "aGV$sbG8", "aGVsbG8=xyz", "a", "ab", "abc", "-_-_", "aGVs=bG8", "=aGVs", "!!!!", ""]
  pool = list("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/-_= \n\t$.")
  while len(out) < n:
    out.append("".join(rng.choice(pool) for _ in range(rng.randint(0, 40))))
  return out


def iso_days(rng: random.Random, n: int) -> list[str]:
  out = ["2026-02-28", "2026-02-29", "2026-02-30", "2026-02-31", "2026-04-31", "2024-02-29", "2026-12-31", "2026-01-01", "2026-03-29"]
  # Invalid Dates (NaN / toISOString throws) and the rest of the ECMAScript date-time format: year-only and
  # year-month forms, year 0000, expanded ±YYYYYY years (-000000 is invalid) and the ±8.64e15 ms edges. V8's
  # legacy fallback for word-y strings ("0Jan") is not covered (FOLLOWUPS).
  out += [
    "garbage", "", "2026-1-5", " 2026-01-05", "2026-01-05 ", "2026-13-01", "2026-00-10", "2026-01-00", "2026-02-32",
    "2026-01-05T10:00", "2026-01-05Z", "20260105", "2026/01/05", "+2026-01-05", "１２３４-01-01", "2026-01-05\n",
    "+002026-01-05", "-000000-01-01", "-000001-01-01", "0000-01-01", "0000-02-29", "9999-12-31", "+010000-01-01",
    "+275760-09-13", "+275760-09-14", "-271821-04-20", "-271821-04-19", "2026", "2026-02", "99999", "+99999-01-01",
  ]
  while len(out) < n:
    if rng.random() < 0.1:
      year = f"{rng.choice('+-')}{rng.randint(0, 280_000):06d}"
      out.append(f"{year}-{rng.randint(0, 13):02d}-{rng.randint(0, 32):02d}")
    else:
      out.append(f"{rng.randint(1970, 2100):04d}-{rng.randint(1, 12):02d}-{rng.randint(1, 31):02d}")
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  PLATFORM.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/utils.ts", "formatCurrency", currency_cases(rng, 5_000), PLATFORM / "format_currency.expected.json.gz", t)
    record("parity:idioms.ts", "intlDecimal", decimal_cases(rng, 5_000), PLATFORM / "intl_decimal.expected.json.gz", t)
    record("src/lib/utils.ts", "formatDate", [[s] for s in date_strings(rng, 3_000)], PLATFORM / "format_date.expected.json.gz", t)
    names = domains(rng, 3_000)
    record("parity:idioms.ts", "domainToAscii", [[s] for s in names], PLATFORM / "domain_to_ascii.expected.json.gz", t)
    record("src/lib/email/domain-name.ts", "normalizeDomainName", [[s] for s in names], PLATFORM / "normalize_domain_name.expected.json.gz", t)
    record("parity:idioms.ts", "base64DecodeHex", [[s] for s in base64_inputs(rng, 2_000)], PLATFORM / "base64_decode.expected.json.gz", t)
    days = iso_days(rng, 2_000)
    record("src/lib/dates/iso.ts", "addDaysIso", [[d, rng.randint(-800, 800)] for d in days], PLATFORM / "add_days_iso.expected.json.gz", t)
    record("src/lib/dates/iso.ts", "daysBetweenIso", [[d, rng.choice(days)] for d in days], PLATFORM / "days_between_iso.expected.json.gz", t)


if __name__ == "__main__":
  main()
