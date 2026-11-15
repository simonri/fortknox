"""Re-record the platform format-output parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_formats.py      # writes the *.expected.json.gz files

| Fixture                                    | TS                                                   | Python                                    |
| ------------------------------------------ | ---------------------------------------------------- | ----------------------------------------- |
| platform/js_number.expected.json.gz        | parity:idioms.ts#jsonNumber (JSON.stringify(x))      | api.common.js_json.js_number              |
| platform/js_string.expected.json.gz        | parity:idioms.ts#jsonString (JSON.stringify(s))      | api.common.js_json.js_string              |
| platform/js_reserialize.expected.json.gz   | parity:idioms.ts#jsonReserialize                     | js_stringify(json_parse(text))            |
| platform/decode_uri_component.expected...  | parity:idioms.ts#decodeUriComponent                  | api.common.content_disposition.decode_... |
| platform/content_disposition.expected...   | src/lib/api/content-disposition.ts#contentDisposition | api.common.content_disposition.content_.. |
| platform/content_disposition_filename...   | ...#contentDispositionFilename                       | ...content_disposition_filename           |
| platform/truncate_ip.expected.json.gz      | src/lib/api/ip.ts#truncateIp                         | api.common.ip.truncate_ip                 |

JSON documents go to Node as text, not as fixture objects: run.mjs writes object keys sorted, so an object argument
would reach JS and Python in different key orders, and key order is one of the things under test.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import math
import random
import struct
import subprocess
import tempfile
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"
SEED = 20261116


def encode(x: object) -> object:
  if isinstance(x, float):
    if math.isnan(x):
      return {"$num": "NaN"}
    if math.isinf(x):
      return {"$num": "Infinity" if x > 0 else "-Infinity"}
    if x == 0:
      return {"$num": "-0" if math.copysign(1, x) < 0 else "0"}
  return x


# ── numbers ─────────────────────────────────────────────────────────────────────────────────────────────────


def numbers(rng: random.Random, n: int) -> list[float]:
  out = [0.0, -0.0, math.nan, math.inf, -math.inf, 5e-324, -5e-324, 2.2250738585072014e-308, 1.7976931348623157e308]
  # The layout switches: exponent form below 1e-6 and from 1e21.
  for base in (1e-7, 1e-6, 1e20, 1e21, 1e-5, 123456789012345680000.0, 1.5e-7, 9.999999999999999e20, 0.000001, 1e300, 1e-300):
    x = base
    for _ in range(4):
      out += [x, -x]
      x = math.nextafter(x, math.inf)
    x = base
    for _ in range(4):
      x = math.nextafter(x, -math.inf)
      out += [x, -x]
  for k in range(-30, 31):
    out += [10.0**k, -(10.0**k), 2.0**k, 1.5 * 10.0**k]
  out += [float(2**53), float(2**53 + 2), float(2**63), 0.1, 0.2, 0.1 + 0.2, 1 / 3, 2 / 3, 100.0, 1.005, 2.675]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.3:
      out.append(rng.randint(-10**8, 10**8) / 100)  # öre amounts
    elif pick < 0.5:
      out.append(float(rng.randint(-(2**60), 2**60)))
    elif pick < 0.8:
      out.append(math.copysign(10 ** rng.uniform(-30, 30), rng.random() - 0.5))
    else:
      bits = rng.getrandbits(64)
      x = struct.unpack("<d", struct.pack("<Q", bits))[0]
      out.append(x)
  return out


# ── strings ─────────────────────────────────────────────────────────────────────────────────────────────────

_POOL = (
  [chr(c) for c in range(0x00, 0x20)]
  + list(" !\"#$%&'()*+,-./09:;<=>?@AZ[\\]^_`az{|}~\x7f")
  + list("åäöÅÄÖéüßæøñ€£©®™   ​﻿�")
  + ["ä", "ö", "Å", "é"]  # NFD Swedish letters
  + ["😀", "𝄞", "🇸🇪", "中文", "日本"]
  + ["\ud800", "\udbff", "\udc00", "\udfff"]  # lone surrogates
)


def random_text(rng: random.Random, max_len: int, pool: list[str] = _POOL) -> str:
  return "".join(rng.choice(pool) for _ in range(rng.randint(0, max_len)))


def strings(rng: random.Random, n: int) -> list[str]:
  out = ["", '"', "\\", "\n\r\t\b\f", "\x00\x1f\x7f", "  ", "\ud800", "\udc00\ud800", "😀", "😀"]
  while len(out) < n:
    out.append(random_text(rng, 12))
  return out


# ── JSON documents ──────────────────────────────────────────────────────────────────────────────────────────

_KEYS = ["0", "1", "2", "9", "10", "01", "00", "-1", "1.5", "1e3", " 1", "4294967294", "4294967295", "99999999999", "a", "b", "z", "A", "id", "", "ä", "😀", "__proto__x"]


def _number_literal(rng: random.Random) -> str:
  pick = rng.random()
  if pick < 0.2:
    return str(rng.randint(-1000, 1000))
  if pick < 0.3:
    return rng.choice(["-0", "0.0", "-0.0", "1.0", "1e2", "1E+3", "1e-7", "1e21", "1.5e300", "1e400", "-1e400", "123456789012345678901234567890", "0.1", "5e-324", "2e-324"])
  if pick < 0.7:
    return f"{rng.randint(-10**6, 10**6) / 100}"
  return repr(math.copysign(10 ** rng.uniform(-25, 25), rng.random() - 0.5))


def _value(rng: random.Random, depth: int) -> str:
  pick = rng.random()
  if depth > 3 or pick < 0.35:
    return _number_literal(rng)
  if pick < 0.5:
    return json.dumps(random_text(rng, 6), ensure_ascii=rng.random() < 0.5)
  if pick < 0.6:
    return rng.choice(["true", "false", "null"])
  if pick < 0.75:
    return "[" + ",".join(_value(rng, depth + 1) for _ in range(rng.randint(0, 4))) + "]"
  keys = [rng.choice(_KEYS) if rng.random() < 0.8 else random_text(rng, 4) for _ in range(rng.randint(0, 7))]
  sep = rng.choice([",", ", ", " ,\n"])
  return "{" + sep.join(f"{json.dumps(k)}:{_value(rng, depth + 1)}" for k in keys) + "}"


def documents(rng: random.Random, n: int) -> list[str]:
  out = [
    '{"x":{"10":1,"9":2}}',
    '{"b":1,"a":2,"1":3,"0":4}',
    '{"a":1,"a":2,"b":3,"a":4}',
    '{"01":1,"1":2,"4294967295":3,"4294967294":4,"-1":5}',
    "NaN",
    "Infinity",
    "-Infinity",
    '{"a": NaN}',
    '{"a": Infinity}',
    "[1, -Infinity]",
    "",
    " ",
    "{",
    "[1,]",
    '{"a":1,}',
    "'a'",
    "01",
    "1.",
    ".5",
    "+1",
    '"\\u00"',
    '"\t"',
    ' \t\n\r{"a":1}\r\n',
    " {}",
    '"\\ud800"',
    "[1e400, -1e400, -0, 1E2]",
  ]
  while len(out) < n:
    doc = _value(rng, 0)
    if rng.random() < 0.05:
      doc = doc.replace("1", "NaN", 1)
    out.append(doc)
  return out


# ── URI components and Content-Disposition ──────────────────────────────────────────────────────────────────

_URI_POOL = list("abcAZ09-_.!~*'();/?:@&=+$,# %") + ["%20", "%2B", "%25", "%2f", "%C3%A5", "%c3%a5", "%E2%82%AC", "%F0%9F%98%80"]
_URI_BAD = ["%", "%2", "%G1", "%zz", "%C3", "%C3%28", "%80", "%C0%80", "%ED%A0%80", "%F4%90%80%80", "%F8%88%80%80%80", "%E2%82", "%FF", "%E0%80%AF"]


def uri_components(rng: random.Random, n: int) -> list[str]:
  out = ["", "%", "abc", "%41%42", "a+b", "\ud800", "%41\udc00", "😀", "å%C3%A5"] + _URI_BAD
  pool = _URI_POOL + _URI_BAD + ["å", "😀", "\ud800", "\udfff"]
  while len(out) < n:
    out.append("".join(rng.choice(pool if rng.random() < 0.15 else _URI_POOL) for _ in range(rng.randint(0, 10))))
  return out


def filenames(rng: random.Random, n: int) -> list[str]:
  out = [
    "faktura.pdf",
    "Kvitto Å.pdf",
    unicodedata.normalize("NFD", "Kvitto Åäö.pdf"),
    'a"b\\c;d.pdf',
    "line\r\nbreak.pdf",
    "!'()*.pdf",
    "😀.png",
    "lone\ud800.pdf",
    "",
    "%41.pdf",
  ]
  pool = _POOL + list("abcdefghijklmnopqrstuvwxyz0123456789-_. ")
  while len(out) < n:
    out.append(random_text(rng, 16, pool) + rng.choice([".pdf", ".jpg", "", ".tar.gz"]))
  return out


def headers(rng: random.Random, n: int, names: list[str]) -> list[str | None]:
  from_names = []
  for name in names[: n // 2]:
    # contentDisposition's own output shape, built here so this file needs no Python port to run.
    fallback = "".join("_" if (c in '"\\;' or not (0x20 <= ord(c) <= 0x7E)) else c for c in name)
    from_names.append(f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{''.join(rng.choice(_URI_POOL) for _ in range(rng.randint(0, 6)))}")
  out: list[str | None] = [
    None,
    "",
    "inline",
    'attachment; filename="a.pdf"',
    "attachment; filename*=UTF-8''%C3%A5.pdf",
    "attachment; FILENAME*=utf-8''%C3%A5.pdf",
    "attachment; filename*=UTF-8''%E0%A4%A.pdf; filename=\"fallback.pdf\"",
    "attachment; filename*=UTF-8''",
    'attachment; filename*=UTF-8\'\'; filename="b.pdf"',
    "attachment;filename*=UTF-8''x.pdf",
    "attachment; filename=\"nbsp.pdf\"",
    "attachment;﻿filename=\"bom.pdf\"",
    "attachment;\x1cfilename=\"fs.pdf\"",
    "attachment;\x1ffilename*=UTF-8''us.pdf",
    "attachment; filename=\"ls.pdf\"",
    "attachment;​filename=\"zwsp.pdf\"",
    'filename="first.pdf"; filename="second.pdf"',
    'attachment; xfilename="no.pdf"',
    'attachment; filename="unterminated.pdf',
  ]
  out += from_names
  ws = [" ", "", "\t", "\n", " ", "　", "\x1c", "﻿", "\u0085"]
  while len(out) < n:
    parts = []
    for _ in range(rng.randint(1, 3)):
      kind = rng.random()
      space = rng.choice(ws)
      if kind < 0.4:
        parts.append(f"{space}filename=\"{random_text(rng, 6, list('abcå;é .'))}\"")
      elif kind < 0.8:
        enc = "".join(rng.choice(_URI_POOL + _URI_BAD) for _ in range(rng.randint(0, 6)))
        parts.append(f"{space}{rng.choice(['filename*', 'FileName*'])}={rng.choice(['UTF-8', 'utf-8', 'UTF8'])}''{enc}")
      else:
        parts.append(rng.choice(["attachment", "inline", " form-data", "name=x"]))
    out.append(";".join(parts))
  return out


def ips(rng: random.Random, n: int) -> list[str | None]:
  out: list[str | None] = [
    None,
    "",
    "203.0.113.7",
    "0.0.0.0",
    "255.255.255.255",
    "256.1.1.1",
    "1.2.3.999",
    "01.02.003.4",
    "1.2.3",
    "1.2.3.4.5",
    "1.2.3.4\n",
    " 1.2.3.4",
    "１.2.3.4",
    "1.2.3.٤",
    "2001:db8:abc:1::1",
    "2001:DB8:ABC:1::1",
    "2001:db8:abc",
    "2001:db8:abc:",
    "::1",
    "fe80::1",
    "2001:0db8:0abc:0001:0000:0000:0000:0001",
    "12345:db8:abc:1::",
    "g001:db8:abc:1::",
    "::ffff:1.2.3.4",
    "unknown",
  ]
  hexd = "0123456789abcdefABCDEFg"
  while len(out) < n:
    pick = rng.random()
    if pick < 0.5:
      out.append(".".join(str(rng.choice([rng.randint(0, 255), rng.randint(0, 999)])).zfill(rng.choice([1, 1, 1, 2, 3])) for _ in range(rng.choice([4, 4, 4, 3, 5]))))
    elif pick < 0.9:
      groups = ["".join(rng.choice(hexd) for _ in range(rng.randint(0, 5))) for _ in range(rng.randint(1, 8))]
      out.append(":".join(groups) + rng.choice(["", ":", "::", "::1"]))
    else:
      out.append(random_text(rng, 8, list("0123456789.:abf ")))
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  PLATFORM.mkdir(exist_ok=True)
  names = filenames(rng, 3000)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("parity:idioms.ts", "jsonNumber", [[x] for x in numbers(rng, 20_000)], PLATFORM / "js_number.expected.json.gz", t)
    record("parity:idioms.ts", "jsonString", [[s] for s in strings(rng, 5_000)], PLATFORM / "js_string.expected.json.gz", t)
    record("parity:idioms.ts", "jsonReserialize", [[d] for d in documents(rng, 5_000)], PLATFORM / "js_reserialize.expected.json.gz", t)
    record("parity:idioms.ts", "decodeUriComponent", [[s] for s in uri_components(rng, 5_000)], PLATFORM / "decode_uri_component.expected.json.gz", t)
    disposition = [[rng.choice(["inline", "attachment"]), name] for name in names]
    record("src/lib/api/content-disposition.ts", "contentDisposition", disposition, PLATFORM / "content_disposition.expected.json.gz", t)  # type: ignore[arg-type]
    record("src/lib/api/content-disposition.ts", "contentDispositionFilename", [[h] for h in headers(rng, 3_000, names)], PLATFORM / "content_disposition_filename.expected.json.gz", t)
    record("src/lib/api/ip.ts", "truncateIp", [[ip] for ip in ips(rng, 5_000)], PLATFORM / "truncate_ip.expected.json.gz", t)


if __name__ == "__main__":
  main()
