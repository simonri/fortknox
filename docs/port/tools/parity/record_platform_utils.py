"""Re-record the platform.api.06 parity fixtures from Accounted (PLAN §6.2): the rest of src/lib/money.ts and
src/lib/utils.ts, the PDF number guard, XML escaping, PII redaction and the UUID and org-number shape rules.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_utils.py        # writes the *.expected.json.gz files

| Fixture (under platform/)                      | TS                                                | Python                                       |
| ---------------------------------------------- | ------------------------------------------------- | -------------------------------------------- |
| truncate_to_whole_kronor.expected.json.gz      | src/lib/money.ts#truncateToWholeKronor            | api.money.truncate_to_whole_kronor           |
| equal_ore.expected.json.gz                     | src/lib/money.ts#equalOre                         | api.money.equal_ore                          |
| is_zero_ore.expected.json.gz                   | src/lib/money.ts#isZeroOre                        | api.money.is_zero_ore                        |
| sum_ore.expected.json.gz                       | src/lib/money.ts#sumOre                           | api.money.sum_ore                            |
| format_amount.expected.json.gz                 | src/lib/utils.ts#formatAmount                     | api.common.format.format_amount              |
| format_whole_kr.expected.json.gz               | src/lib/utils.ts#formatWholeKr                    | api.common.format.format_whole_kr            |
| format_date_time.expected.json.gz              | src/lib/utils.ts#formatDateTime                   | api.common.format.format_date_time           |
| format_date_long.expected.json.gz              | src/lib/utils.ts#formatDateLong                   | api.common.format.format_date_long           |
| swedish_today.expected.json.gz                 | src/lib/utils.ts#swedishToday                     | api.common.format.swedish_today              |
| format_org_number.expected.json.gz             | src/lib/utils.ts#formatOrgNumber (b0b481b9d)      | api.common.format.format_org_number          |
| utc_date_stamp.expected.json.gz                | src/lib/utils.ts#utcDateStamp (b0b481b9d)         | api.common.format.utc_date_stamp             |
| format_kronor.expected.json.gz                 | src/lib/utils.ts#formatKronor                     | api.common.format.format_kronor              |
| format_row_amount.expected.json.gz             | src/lib/utils.ts#formatRowAmount                  | api.common.format.format_row_amount          |
| to_single_line.expected.json.gz                | src/lib/utils.ts#toSingleLine                     | api.common.utils.to_single_line              |
| is_valid_exchange_rate.expected.json.gz        | src/lib/utils.ts#isValidExchangeRate              | api.common.utils.is_valid_exchange_rate      |
| pdf_number_text.expected.json.gz               | src/lib/pdf/number-text.ts#pdfNumberText          | api.common.pdf.number_text.pdf_number_text   |
| pdf_amount.expected.json.gz                    | src/lib/pdf/number-text.ts#pdfAmount              | api.common.pdf.number_text.pdf_amount        |
| format_date_sv.expected.json.gz                | src/lib/pdf/number-text.ts#formatDateSv           | api.common.pdf.number_text.format_date_sv    |
| format_date_sv_legacy.expected.json.gz         | src/lib/pdf/number-text.ts#formatDateSv           | api.common.pdf.number_text.format_date_sv    |
| escape_xml.expected.json.gz                    | src/lib/xml/escape.ts#escapeXml                   | api.common.xml.escape_xml                    |
| redact_string.expected.json.gz                 | src/lib/observability/redact.ts#redactString      | api.common.observability.redact.redact_string |
| is_uuid.expected.json.gz                       | src/lib/invariants/uuid.ts#isUuid                 | api.common.invariants.uuid.is_uuid           |
| format_org_number_display.expected.json.gz     | src/lib/invariants/org-number.ts#formatOrgNumberDisplay | api.common.invariants.org_number.format_org_number_display |
| multiply_ore.expected.json.gz                  | src/lib/money.ts#multiplyOre                      | api.money.multiply_ore                       |
| round_to_whole_kronor.expected.json.gz         | src/lib/money.ts#roundToWholeKronor               | api.money.round_to_whole_kronor              |
| whole_krona_percentage.expected.json.gz        | src/lib/money.ts#wholeKronaPercentage             | api.money.whole_krona_percentage             |
| parse_decimal_input.expected.json.gz           | src/lib/money.ts#parseDecimalInput                | api.money.parse_decimal_input                |
| parse_amount_input.expected.json.gz            | src/lib/money.ts#parseAmountInput                 | api.money.parse_amount_input                 |
| parse_swedish_amount.expected.json.gz          | src/lib/money.ts#parseSwedishAmount               | api.money.parse_swedish_amount               |
| infer_decimal_mark.expected.json.gz            | src/lib/money.ts#inferDecimalMark                 | api.money.infer_decimal_mark                 |
| parse_amount_term.expected.json.gz             | src/lib/money.ts#parseAmountTerm                  | api.money.parse_amount_term                  |
| format_amount_input.expected.json.gz           | src/lib/money.ts#formatAmountInput                | api.money.format_amount_input                |

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import math
import random
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"
SEED = 20261206
LEGACY_SEED = 20261115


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


def amounts(rng: random.Random, n: int) -> list[float]:
  out = [0.0, -0.0, math.nan, math.inf, -math.inf, 0.004, 0.005, 0.0051, -0.004, -0.005, -0.0051, 0.01, -0.01, 0.5, -0.5]
  out += [1.005, -1.005, 2.675, 10.075, 8.575, 16073.84, -16073.84, 16073.999999999996, 16074.000000000002, 0.1 + 0.2]
  out += [0.9999999999999999, -0.9999999999999999, 0.995, -0.995, 0.994, -0.994, 1e21, -1e21, 1e-7, 5e-324, 1.7976931348623157e308]
  for whole in (0, 1, 9, 99, 999, 12345, 999_999, 10**9, 10**13):
    for cents in (0, 5, 49, 50, 51, 95, 99):
      for tail in ("", "5", "49", "51", "9999"):
        v = float(f"{whole}.{cents:02d}{tail}")
        out += [v, -v]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.4:
      out.append(rng.randint(-10**11, 10**11) / 100)
    elif pick < 0.6:
      out.append(rng.randint(-10**7, 10**7) / 1000 + 0.0005 * rng.choice([1, -1]))
    elif pick < 0.8:
      out.append(math.copysign(10 ** rng.uniform(-8, 22), rng.random() - 0.5))
    else:
      out.append(sum(rng.choice([0.1, 0.2, 0.3, 1.1, 19.99, 0.07]) for _ in range(rng.randint(1, 8))) * rng.choice([1, -1]))
  return out


def date_strings(rng: random.Random, n: int) -> list[str]:
  out = [
    "2026-05-09", "2026-01-15", "2024-02-29", "2023-02-29", "2026-13-01", "2026-04-31", "202403-02-05", "", "abc",
    "2026-07-01T00:00:00Z", "2026-06-30T22:30:00Z", "2026-06-30T23:30:00+02:00", "2026-06-30T23:30:00-02:00",
    "2026-06-30T23:30:59.999Z", "2026-06-30 12:00", "2026-06-30T24:00", "2026-06-30T12", "2026-06-30T12:30:45,5",
    "20260630", "2026-06", "2026", "2026-W01", "2026-001", "+002026-06-30", "0000-01-01", "0001-01-01", "0999-12-31",
    "9999-12-31", "2026-06-30T12:00:00+0530", "2026-06-30T12:00:00+05", "2026-6-3", " 2026-06-30", "2026-06-30T",
    "2026-06-30Z", "2026-12-31T23:59:59.999-00:30", "2026-02-30", "2026-02-31T10:00", "2026-01-05T10:00:00.1234Z",
    "2026-01-05T24:00:00Z", "2026-01-05T23:59:60Z", "2026-01-05t10:00:00z", "-000001-01-01", "+010000-01-01",
    # Postgres' text timestamps and the other numeric forms V8's legacy parser reads.
    "2026-06-30 12:00:00+00", "2026-06-30 12:00:00.123456+00", "2026-06-30 23:30:00+05", "2026-06-30 00:30:00 +05:30",
    "2026-06-30 00:30:00-0130", "2026-6-3 1:2", "2026-06-30 25:00", "2026-06-30T12:00:00+05", "2026-06-30  12:00 Z",
  ]
  for m in range(1, 13):
    out.append(f"2026-{m:02d}-01")
  while len(out) < n:
    y = rng.choice([rng.randint(1900, 2100), rng.randint(1, 9999)])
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
  # Appended after the seeded loop so the rng draws (and every later fixture) stay as they were. Non-ASCII digits,
  # which Python's \d and int() read and JS does not; line terminators, which Python's `$` and `.` treat differently;
  # the blanks V8's date parser skips (JS WhiteSpace, \n, \r) and the ones it does not; blanks around a T time.
  return out + [
    "２０２６-01-01", "٢٠٢٦-01-01", "2026-01-01T１２:00", "2026-01-0１", "2026-0１-01", "2026-01-01T12:00:00+0１:00",
    "2026-01-01 １２:00", "2026-01-01\n", "2026-01-01T12:00\n", "2026-01-01T12:00Z\n", "2026-01-01T12:00+01:00\n", "2026\n",
    "2026-01-01\u00a0", "\u00a02026-01-01", "\ufeff2026-01-01", "2026-01-01\u3000", "2026-01-01\u2028", "2026-01-01\x85",
    "2026-01-01\x1c", "2026-01-01\t12:00", "2026-01-01 12:00:00+00\x85", "2026-01-01 12:00 ", "2026-01-01T12:00 ",
    "2026-01-01T12:00Z ", "2026-01-01T12:00 +01:00", " 2026-01-01T12:00", "2026-1-1T12:00", "2026-01-01T1:2",
    "20260-01-01T12:00", "2026-01-01T12:00:0", "2026-01-01t12:00:00+0100", "2026-01-01T12:00:00 z",
  ]


def legacy_date_strings(rng: random.Random, n: int) -> list[str]:
  """V8's legacy date grammar (what `new Date(s)` reads past the ES5 format): slash and dot dates, month and day
  names, AM/PM, GMT/UTC/UT/Z and the US zone names, ±H/±HH/±HHMM/±HH:MM offsets, parenthesised comments, two-digit
  years, garbage words, and the seeded mix of their tokens. Its own rng, so the other fixtures stay byte-identical."""
  out = [
    "2026/06/03", "2026/6/3", "06/03/2026", "6/3/26", "6/3/99", "6/3/50", "6/3/49", "31/12/2026", "2026.06.03",
    "2026-06-30 12:00:00 +2", "2026-06-30 12:00:00 -2", "2026-06-30 23:00:00 +12", "2026-06-30 12:00:00 GMT",
    "2026-06-30 12:00:00 UTC", "2026-06-30 12:00:00 UT", "2026-06-30 12:00:00 Z", "2026-06-30 12:00:00 EST",
    "2026-06-30 23:00:00 PDT", "2026-06-30 12:00:00 GMT+0200", "2026-06-30 12:00:00 GMT-08:00", "2026-06-30 12:00:00 GMT+123",
    "2026-06-30 12:00:00 GMT+12345", "Tue Jun 30 2026", "Tue Jun 30 2026 12:00:00 GMT+0200 (Central European Summer Time)",
    "Jun 30 2026", "30 Jun 2026", "June 30, 2026", "30 June 2026 10:00 PM", "Jun 30 2026 12:00 AM", "Jun 30 2026 12:00 PM",
    "Jun 30 2026 13:00 PM", "Jun 30", "Junk 30 2026", "Jun-30-2026", "30-Jun-2026", "2026 Jun 30", "Thu, 01 Jan 1970 00:00:00 GMT",
    "Mon, 15 Nov 2026 08:12:31 +0000", "2026-06-30 (comment) 12:00", "(x) 2026-06-30", "2026-06-30 (unterminated",
    "2026-06-30 ((nested) more) 10:00", "foo 2026-06-30", "foo2026-06-30", "2026-06-30 foo", "2026-06-30)", "2026-06-30 12:00 )",
    "2026-06-30 12::", "2026-06-30 12:30:45.5", "2026-06-30 12:30:45.1234567891", "2026-06-30 12.30", "12:00 2026-06-30",
    "2026-06-30T12:00:00 GMT", "2026-06-30 T12:00", "2", "879", "2026-001", "1975-", "-000000", "-000000-01-01",
    "+002026-06-30 10:00", "2026-06-30 24:00", "2026-06-30 24:00:01", "2026-06-30 12:60", "2026-06-30 12:00:60",
    "0/0/0", "13/1/2026", "1/32/2026", "2026/02/30", "2026-02-30 10:00", "1 2 3 4", "Z 2026-06-30", "UTC+2 2026-06-30",
    "2026-06-30 12:00 am", "2026-06-30 0:00 am", "2026-06-30 12 pm", "pm 2026-06-30", "Dec 25, 1995 13:30 GMT+0100",
    " 2026-06-30", "2026-06-30 ", "2026-06-30 12:00", "2026\x1c06\x1c30", "2026-06-30\x00", "(\x00) 2026-06-30",
  ]
  months = ["Jan", "feb", "MAR", "April", "may", "June", "Jul", "aug", "Sept", "October", "nov", "December"]
  days = ["Mon", "tue", "Wednesday", "", "Fri,"]
  zones = ["", " GMT", " UTC", " Z", " z", " EST", " cdt", " PST", " +2", " -0530", " +05:30", " GMT+1", " UTC-0800", " (CET)"]
  seps = ["/", "-", ".", " ", ", "]
  while len(out) < n:
    y = rng.choice([rng.randint(1900, 2100), rng.randint(0, 99), rng.randint(1, 9999)])
    m = rng.randint(0, 13)
    d = rng.randint(0, 32)
    sep = rng.choice(seps)
    time = rng.choice(["", f" {rng.randint(0, 25)}:{rng.randint(0, 61):02d}", f" {rng.randint(0, 25)}:{rng.randint(0, 61):02d}:{rng.randint(0, 61):02d}"])
    if time and rng.random() < 0.2:
      time += rng.choice([" AM", " PM", " am", "pm"])
    zone = rng.choice(zones) if time or rng.random() < 0.3 else ""
    shape = rng.random()
    if shape < 0.3:
      date = f"{y}{sep}{m}{sep}{d}"
    elif shape < 0.55:
      date = f"{m}{sep}{d}{sep}{y}"
    elif shape < 0.8:
      date = f"{rng.choice(days)} {rng.choice(months)} {d} {y}".strip()
    else:
      date = f"{d} {rng.choice(months)}{rng.choice(['', ','])} {y}"
    out.append(f"{date}{time}{zone}")
  return out


def instants(rng: random.Random, n: int) -> list[dict[str, str]]:
  # Around Stockholm's midnight in both DST regimes, the DST switches, and random instants.
  out = [
    "2026-05-27T21:59:59.999Z", "2026-05-27T22:00:00.000Z", "2026-01-15T22:59:59.999Z", "2026-01-15T23:00:00.000Z",
    "2026-03-29T00:59:59.999Z", "2026-03-29T01:00:00.000Z", "2026-10-25T00:59:59.999Z", "2026-10-25T01:00:00.000Z",
    "1970-01-01T00:00:00.000Z", "2000-02-29T12:00:00.000Z", "2099-12-31T23:30:00.000Z", "0999-06-01T00:00:00.000Z",
  ]
  while len(out) < n:
    ms = rng.randint(0, 4_102_444_800_000)
    secs, milli = divmod(ms, 1000)
    out.append(datetime.fromtimestamp(secs, UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{milli:03d}Z")
  return [{"$date": s} for s in out]


def org_numbers(rng: random.Random, n: int) -> list[str]:
  out = [
    "5560125790", "556012-5790", "556012 5790", "165560125790", "16556012-5790", " 556012 - 5790 ", "198001011231",
    "19800101-1231", "556012579001", "SE556012579001", "BE0123456789", "nonsense", "", "55601", "5560125790x",
    "556012 5790", "556012\t5790", "556012–5790", "５５６０１２５７９０", "SE 556012-5790 01", "1982090948720001",
  ]
  pool = list("0123456789-  ")
  while len(out) < n:
    out.append("".join(rng.choice(pool) for _ in range(rng.randint(0, 16))))
  return out


def pii_strings(rng: random.Random, n: int) -> list[str]:
  out = [
    "payment for 800101-1234 failed", "customer 19800101-1234", "company 57484518-3409-4b29-9d23-5d22f08bda63 ok",
    "auth failed for key gnubok_sk_live_abc123 on /v1", "invite gnubok_inv_XyZ_9 expired",
    "payout to SE4550000000058398257466 bounced", "iban SE45 5000 0000 0583 9825 7466 rejected",
    "reminder sent to anna.svensson@example.com just now", "installing @anthropic-ai/bedrock-sdk@0.29.1",
    "key gnubok_sk_live_secret1 for anna@example.com on SE4550000000058398257466", "plain harmless message",
    "8001011234", "800101-12345", "a800101-1234", "800101_1234", "bankgiro 123456-7890", "ref 202312-1234",
    "SE45 5000 0000 0583 9825 7466", "SE45  5000 0000 0583 9825 7466", "XSE4550000000058398257466",
    "57484518-3409-4B29-9D23-5D22F08BDA63", "5748451834094b299d235d22f08bda63", "user+tag@sub.example.co.uk",
    "a@b.c", "[REDACTED_EMAIL]", "[REDACTED]", "gnubok_sk_", "GNUBOK_SK_abc", "gnubok_pk_abc", "tel 070-1234567",
    "19800101-1234-57484518-3409-4b29-9d23-5d22f08bda63", "٨٠٠١٠١-١٢٣٤", "800101 1234", "800101-1234\n",
  ]
  words = ["payment", "for", "id", "key", "to", "SE", "gnubok_sk_", "gnubok_inv_", "@", ".com", "-", "_", " ", "\n", " "]
  while len(out) < n:
    parts: list[str] = []
    for _ in range(rng.randint(1, 6)):
      pick = rng.random()
      if pick < 0.25:
        parts.append("".join(rng.choice("0123456789") for _ in range(rng.randint(1, 14))))
      elif pick < 0.4:
        parts.append(f"{rng.randint(0, 999999):06d}{rng.choice(['-', '', ' '])}{rng.randint(0, 9999):04d}")
      elif pick < 0.5:
        parts.append("SE" + "".join(rng.choice("0123456789 ") for _ in range(rng.randint(20, 30))))
      elif pick < 0.6:
        parts.append("".join(rng.choice("abcxyz._+-") for _ in range(rng.randint(1, 6))) + "@" + rng.choice(["ex.se", "a.b.com", "1.2.3", "x.c"]))
      elif pick < 0.7:
        parts.append(f"{rng.getrandbits(32):08x}-{rng.getrandbits(16):04x}-{rng.getrandbits(16):04x}-{rng.getrandbits(16):04x}-{rng.getrandbits(48):012x}")
      else:
        parts.append(rng.choice(words))
    out.append(rng.choice([" ", "", "-", ":"]).join(parts))
  return out


def number_texts(rng: random.Random, n: int) -> list[str]:
  out = ["-0", "−0", "-0,00", "−0,00", "-0.00", "-0,01", "−0,01", "-0,", "-0.0.0", "--0", "-00", "−4 684,24", "20 316", "", "−1 −2", "-0,00\n"]
  pool = list("0123456789,.-−  ")
  while len(out) < n:
    out.append("".join(rng.choice(pool) for _ in range(rng.randint(0, 10))))
  return out


def uuid_strings(rng: random.Random, n: int) -> list[str]:
  out = [
    "123e4567-e89b-12d3-a456-426614174000", "123E4567-E89B-12D3-A456-426614174000", "00000000-0000-0000-0000-000000000000",
    "123e4567e89b12d3a456426614174000", "123e4567-e89b-12d3-a456-42661417400", "123e4567-e89b-12d3-a456-426614174000,x.eq.1",
    " 123e4567-e89b-12d3-a456-426614174000", "123e4567-e89b-12d3-a456-426614174000\n", "", "g23e4567-e89b-12d3-a456-426614174000",
  ]
  while len(out) < n:
    out.append("".join(rng.choice("0123456789abcdefABCDEFg-") if c != "-" or rng.random() < 0.1 else "-" for c in "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"))
  return out


def xml_strings(rng: random.Random, n: int) -> list[str]:
  out = ["", "a & b", "<tag attr=\"v\">'x'</tag>", "&amp;", "&&<<>>\"\"''", "Åsa & Öberg AB", "plain"]
  pool = list("ab&<>\"' åä\n")
  while len(out) < n:
    out.append("".join(rng.choice(pool) for _ in range(rng.randint(0, 12))))
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def amount_texts(rng: random.Random, n: int) -> list[str]:
  """What people type and files carry as amounts: groupings, both decimal marks, signs and dashes, "kr", and junk."""
  out = ["", " ", "-", "+", ".", ",", "-.", ".5", "-.5", "5.", "5,", "0", "-0", "-0,00", "−12,5", "–12,5", "+12,50"]
  out += ["12 345,67", "12 345,67", "12 345,67", "1.234,56", "1,234.56", "1.234", "1.234.567", "1,234", "1,234,567", "12,3,4"]
  out += ["349.000", "349,000", "349.00", "1422.190", "0,5", "1.005", "1,005", "12 500 kr", "12500KR", "kr", "1e5", "Infinity", "NaN"]
  out += ["9" * 400, "9" * 400 + ",5", "0x10", "1_000", "١٢٣", "12-3", "--1", "1..2", "1,,2", "1.2.3,4", "abc", "12a"]
  out += ["  -1 234,5 kr ", "\t1234.5\n", "1 2 3 4", "12 34,5", "0,004", "0,005", "-0,005", "2,675", "10,075", "8,575"]
  signs = ["", "", "", "-", "−", "+", "–", "‐"]
  groups = ["", "", " ", " ", " ", ".", ","]
  marks = [",", ".", ""]
  tails = ["", "", "", " kr", "kr", "KR"]
  while len(out) < n:
    whole = str(rng.choice([0, 1, 9, 12, 123, 1234, 12345, 123456, 1234567, rng.randint(0, 10**12)]))
    group = rng.choice(groups)
    if group and rng.random() < 0.8:
      head = len(whole) % 3 or 3
      whole = whole[:head] + "".join(group + whole[i : i + 3] for i in range(head, len(whole), 3))
    mark = rng.choice(marks)
    fraction = "".join(rng.choice("0123456789") for _ in range(rng.choice([0, 1, 2, 2, 2, 3, 4])))
    text = rng.choice(signs) + whole + (mark + fraction if mark else "") + rng.choice(tails)
    if rng.random() < 0.05:
      i = rng.randrange(len(text) + 1)
      text = text[:i] + rng.choice("abc.,- +") + text[i:]
    out.append(text)
  return out


def record_money_at_pin(t: Path) -> None:
  """The money.ts functions f55bc8614 added (platform.delta.07), from a seed of their own so the fixtures above keep
  their inputs."""
  rng = random.Random(SEED + 7)
  money = amounts(rng, 6_000)
  rates = [11.5, 0.0912, 10.4567, 1.0, 0.5, 33.33, 100.0, 1e-6, 123456.789, 9.99, -1.5]
  products = [[a, rng.choice([rng.choice(rates), rng.choice(money), round(rng.uniform(0, 20), rng.randint(0, 6))])] for a in money]
  products += [[33.33, 11.5], [-33.33, 11.5], [0.0, -5.0], [-0.0, 3.0], [math.nan, 1.0], [1.0, math.inf], [0.001, 0.004], [-0.001, 4.0]]
  products += [[1e21, 1.5], [1e-7, 1e-7], [5e-324, 1.0], [1.7976931348623157e308, 1.0], [0.1, 0.2], [1.005, 1.0], [2.675, -1.0]]
  record("src/lib/money.ts", "multiplyOre", products, PLATFORM / "multiply_ore.expected.json.gz", t)
  record("src/lib/money.ts", "roundToWholeKronor", [[v] for v in money], PLATFORM / "round_to_whole_kronor.expected.json.gz", t)
  percentages = [0.0, 0.7, 1.0, 2.5, 5.0, 6.0, 12.0, 25.0, 30.0, 31.42, 50.0, 100.0, -0.7, 0.005, 33.333]
  shares = [[a, rng.choice([rng.choice(percentages), round(rng.uniform(0, 100), rng.randint(0, 3))])] for a in money]
  shares += [[1000.0, 0.7], [-1000.0, 0.7], [-1.0, 0.7], [math.nan, 1.0], [1.0, math.inf], [1e21, 50.0]]
  record("src/lib/money.ts", "wholeKronaPercentage", shares, PLATFORM / "whole_krona_percentage.expected.json.gz", t)
  texts = amount_texts(rng, 8_000)
  record("src/lib/money.ts", "parseDecimalInput", [[s] for s in texts] + [[None]], PLATFORM / "parse_decimal_input.expected.json.gz", t)
  record("src/lib/money.ts", "parseAmountInput", [[s] for s in texts] + [[None]], PLATFORM / "parse_amount_input.expected.json.gz", t)
  swedish: list[list[object]] = [[s] for s in texts] + [[s, rng.choice([".", ","])] for s in texts[:4_000]]
  swedish += [[v] for v in money[:2_000]] + [[None], [math.nan], [math.inf], [-0.0], [1.005]]
  record("src/lib/money.ts", "parseSwedishAmount", swedish, PLATFORM / "parse_swedish_amount.expected.json.gz", t)
  columns = [[[rng.choice(texts) for _ in range(rng.randint(0, 6))] + rng.choice([[], [None], [""]])] for _ in range(3_000)]
  columns += [[["1.234", "349.00"]], [["1.234", "349,00"]], [["1.234"]], [["349.000", "1,5"]], [["0,5", "1.234,00"]], [[]]]
  record("src/lib/money.ts", "inferDecimalMark", columns, PLATFORM / "infer_decimal_mark.expected.json.gz", t)
  record("src/lib/money.ts", "parseAmountTerm", [[s] for s in texts], PLATFORM / "parse_amount_term.expected.json.gz", t)
  fields = [[v] for v in money] + [[v, rng.choice([",", "."])] for v in money[:3_000]]
  record("src/lib/money.ts", "formatAmountInput", fields, PLATFORM / "format_amount_input.expected.json.gz", t)


def record_utils_at_pin(t: Path) -> None:
  """The utils.ts functions f55bc8614 added (platform.delta.07), from a seed of their own."""
  rng = random.Random(SEED + 11)
  money = amounts(rng, 4_000)
  record("src/lib/utils.ts", "formatKronor", [[v] for v in money], PLATFORM / "format_kronor.expected.json.gz", t)
  currencies = [None, "", "SEK", "EUR", "USD", "NOK", "sek", "&#107;&#114;", "XYZ"]
  rows = [[v, rng.choice(currencies)] for v in money] + [[v] for v in money[:500]]
  record("src/lib/utils.ts", "formatRowAmount", rows, PLATFORM / "format_row_amount.expected.json.gz", t)
  lines = ["", " ", "a", " a ", "a\nb", "a\r\nb", "a\t\tb", "a\u00a0b", "\u2028a\u2029", "\ufeffa\ufeff", "a\u0085b", "a\u001cb"]
  pieces = ["Konsult", "timmar", "\n", "\r\n", "  ", "\t", "\u00a0", "\u202f", "\u3000", "\u200b", "\ufeff", "\u0085", "x"]
  lines += ["".join(rng.choice(pieces) for _ in range(rng.randint(0, 8))) for _ in range(2_000)]
  record("src/lib/utils.ts", "toSingleLine", [[s] for s in lines] + [[None]], PLATFORM / "to_single_line.expected.json.gz", t)


def main() -> None:
  rng = random.Random(SEED)
  PLATFORM.mkdir(exist_ok=True)
  money = amounts(rng, 20_000)
  dates = date_strings(rng, 3_000)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/money.ts", "truncateToWholeKronor", [[v] for v in money], PLATFORM / "truncate_to_whole_kronor.expected.json.gz", t)
    record("src/lib/money.ts", "isZeroOre", [[v] for v in money], PLATFORM / "is_zero_ore.expected.json.gz", t)
    pairs = [[a, rng.choice([a, a + rng.choice([0.004, 0.005, 0.0050000001, 0.006, -0.005, 0.01]), rng.choice(money)])] for a in money[:10_000]]
    record("src/lib/money.ts", "equalOre", pairs, PLATFORM / "equal_ore.expected.json.gz", t)
    sums = [[[rng.choice(money[:5_000]) for _ in range(rng.randint(0, 12))]] for _ in range(5_000)]
    sums += [[[0.1, 0.2]], [[0.1] * 10], [[1.005]], [[-0.0]], [[]], [[1e308, 1e308]], [[0.1, -0.1, 0.005]]]
    record("src/lib/money.ts", "sumOre", sums, PLATFORM / "sum_ore.expected.json.gz", t)
    record("src/lib/utils.ts", "formatAmount", [[v] for v in money[:10_000]], PLATFORM / "format_amount.expected.json.gz", t)
    record("src/lib/utils.ts", "formatWholeKr", [[v] for v in money[:10_000]], PLATFORM / "format_whole_kr.expected.json.gz", t)
    record("src/lib/utils.ts", "formatDateTime", [[s] for s in dates], PLATFORM / "format_date_time.expected.json.gz", t)
    # The seeded locale draw covers the first 3 000 dates only, so the appended cases leave the rng where it was.
    long_cases = [[s, rng.choice(["sv", "en", "de"])] for s in dates[:3_000]]
    long_cases += [[s, ["sv", "en", "de"][i % 3]] for i, s in enumerate(dates[3_000:])]
    record("src/lib/utils.ts", "formatDateLong", long_cases, PLATFORM / "format_date_long.expected.json.gz", t)
    moments = instants(rng, 2_000)
    record("src/lib/utils.ts", "swedishToday", [[m] for m in moments], PLATFORM / "swedish_today.expected.json.gz", t)
    # utcDateStamp and formatOrgNumber left utils.ts at f55bc8614: their fixtures stay the b0b481b9d recordings while
    # their ports have callers (platform.delta.07).
    orgs = org_numbers(rng, 2_000)
    orgs += ["250175+0112", "250175 +0112", "+46701234567", "+4670123456", "83" + "5560125790", "175560125790", "165560125790"]
    orgs += ["2002010112360001", "19800374-0118", "800374+0118", "556012-5790 ", " - "]
    record("src/lib/invariants/org-number.ts", "formatOrgNumberDisplay", [[s] for s in orgs], PLATFORM / "format_org_number_display.expected.json.gz", t)
    rates = [None, 0.0, -0.0, 1e-9, 1.0, 99999.99, 100000.0, 100000.00000001, math.nan, math.inf, -1.0, 11.2345]
    record("src/lib/utils.ts", "isValidExchangeRate", [[r] for r in rates], PLATFORM / "is_valid_exchange_rate.expected.json.gz", t)
    record("src/lib/pdf/number-text.ts", "pdfNumberText", [[s] for s in number_texts(rng, 2_000)], PLATFORM / "pdf_number_text.expected.json.gz", t)
    record("src/lib/pdf/number-text.ts", "pdfAmount", [[v] for v in money[:5_000]], PLATFORM / "pdf_amount.expected.json.gz", t)
    record("src/lib/pdf/number-text.ts", "formatDateSv", [[s] for s in dates], PLATFORM / "format_date_sv.expected.json.gz", t)
    legacy = legacy_date_strings(random.Random(LEGACY_SEED), 3_000)
    record("src/lib/pdf/number-text.ts", "formatDateSv", [[s] for s in legacy], PLATFORM / "format_date_sv_legacy.expected.json.gz", t)
    record("src/lib/xml/escape.ts", "escapeXml", [[s] for s in xml_strings(rng, 1_000)], PLATFORM / "escape_xml.expected.json.gz", t)
    record("src/lib/observability/redact.ts", "redactString", [[s] for s in pii_strings(rng, 5_000)], PLATFORM / "redact_string.expected.json.gz", t)
    record("src/lib/invariants/uuid.ts", "isUuid", [[s] for s in uuid_strings(rng, 1_000)], PLATFORM / "is_uuid.expected.json.gz", t)
    record_money_at_pin(t)
    record_utils_at_pin(t)


if __name__ == "__main__":
  main()
