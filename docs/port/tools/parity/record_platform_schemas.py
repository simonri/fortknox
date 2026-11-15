"""Re-record the lib/api/schemas.ts parity fixtures (platform.api.02) from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_schemas.py      # writes the *.expected.json.gz files

| Fixture                                      | TS (parity:schemas_oracle.ts)              | Python                                       |
| -------------------------------------------- | ------------------------------------------ | -------------------------------------------- |
| platform/js_trim.expected.json.gz            | jsTrim (String#trim)                       | api.common.zod.js_trim                       |
| platform/https_url.expected.json.gz          | httpsUrl (the payment_link_url refine)     | api.common.api_schemas.invoices._is_https_url |
| platform/zod_url.expected.json.gz            | zodUrl (z.string().url()'s new URL check)  | api.common.whatwg_url.url_parses(js_trim(v)) |
| platform/schema_shapes.expected.json.gz      | shapeKeys (Object.keys of every shape)     | model_fields of the ported models            |
| platform/owner_constants.expected.json.gz    | ownerConstants                             | the owner packages' copied constants         |
| platform/schema_issues.expected.json.gz      | zodIssues (safeParse: data and all issues) | api.common.zod.safe_parse + zod_output       |
| platform/schema_near_valid.expected.json.gz  | zodIssues of nearValid's bodies, mutated   | api.common.zod.safe_parse + zod_output       |

Request bodies go to Node as JSON text, so both sides see the same key order. The inputs are seeded, so a
re-record against the same Accounted commit reproduces the files byte for byte.
"""

import gzip
import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"
CASES = HERE / "schema_issue_cases.json"
SEED = 20261117


# ── String#trim ─────────────────────────────────────────────────────────────────────────────────────────────


def trim_cases() -> list[str]:
  out = []
  for cp in range(0x10000):
    if 0xD800 <= cp <= 0xDFFF:
      continue
    ch = chr(cp)
    out.append(f"{ch}a{ch}")
  out += ["", " ", "\ufeff\ufeff", "\x1c\x1d\x1e\x1f", "\x85a\x85", " \t a b \n ", "\u200b x \u200b"]
  return out


# ── URLs ────────────────────────────────────────────────────────────────────────────────────────────────────

_FIXED_URLS = [
  "https://my shop.se/x",
  "https://a<b.se",
  "https://exa%20mple.se",
  "https://1.2.3.999/",
  "https://1.2.3.4/",
  "https://example.com",
  "https://example.com/pay?x=1#f",
  "HTTPS://EXAMPLE.COM",
  "https:example.com",
  "https:/example.com",
  "https:\\\\example.com",
  "https:///example.com",
  "https://",
  "https://:443",
  "https://user@",
  "https://user:pw@example.com",
  "https://@example.com",
  "https://a@b@example.com",
  "https://example.com:443",
  "https://example.com:65535",
  "https://example.com:65536",
  "https://example.com:",
  "https://example.com:1a",
  "https://example.com:00000000000000000080",
  "https://[::1]",
  "https://[::1",
  "https://[1:2:3:4:5:6:7:8]",
  "https://[1:2:3:4:5:6:7:8:9]",
  "https://[::ffff:1.2.3.4]",
  "https://[::ffff:1.2.3.256]",
  "https://[::ffff:01.2.3.4]",
  "https://[1::2::3]",
  "https://[:1]",
  "https://[1:]",
  "https://[g::]",
  "https://0x7f.1",
  "https://0x100000000",
  "https://4294967295",
  "https://4294967296",
  "https://1.2.3.4.5",
  "https://1.2.3.4.",
  "https://1.2.3.4..",
  "https://08.1.1.1",
  "https://07.1.1.1",
  "https://0x.1",
  "https://a.0x",
  "https://a.0xg",
  "https://a.09",
  "https://example.1a",
  "https://example.com.",
  "https://..",
  "https://.",
  "https://a..b",
  "https://räksmörgås.se",
  "https://RÄKSMÖRGÅS.SE",
  "https://xn--rksmrgs-5wao1o.se",
  "https://xn--a.se",
  "https://xn--.se",
  "https://xn--abc.se",
  "https://XN--RKSMRGS-5WAO1O.SE",
  "https://☃.net",
  "https://faß.de",
  "https://ＥＸＡＭＰＬＥ.com",
  "https://exa\u3002mple",
  "https://a\u200db.se",
  "https://\u0301a.se",
  "https://ש.example",
  "https://1a.ש",
  "https://a\u05d0.se",
  "https://\ufffd.se",
  "https://%ef%bf%bd.se",
  "https://%c3%a5.se",
  "https://%c3.se",
  "https://%zz.se",
  "https://%41.se",
  "https://a%2eb.se",
  "https://a_b.se",
  "https://a*b.se",
  "https://a!b.se",
  "https://a$b.se",
  "https://a~b.se",
  "https://a^b.se",
  "https://a|b.se",
  "https://a`b.se",
  "https://a{b.se",
  "https://a\"b.se",
  "https://a'b.se",
  "https://a\x7fb.se",
  "https://a\x01b.se",
  "https://a\u00adb.se",
  "https://\u00ad.se",
  " https://example.com ",
  "\x00https://example.com\x1f",
  "\ufeffhttps://example.com",
  "https://exa\tmple.com",
  "https://exa\nmple.com",
  "https://example.com\\path",
  "https://example.com#frag with space",
  "https://example.com/path with space",
  "https://example.com?q=<>",
  "http://example.com",
  "ftp://example.com",
  "wss://example.com",
  "file:///etc/passwd",
  "file://host/x",
  "file://a b/x",
  "file://C:/x",
  "file://localhost/x",
  "mailto:a@b.se",
  "foo://a b",
  "foo://a%20b",
  "foo://[::1]",
  "foo://user@",
  "foo://:80",
  "foo://host:99999",
  "foo:",
  "javascript:alert(1)",
  "1https://example.com",
  "https",
  "",
  "//example.com",
  "example.com",
  "h_ttps://x",
  "a+b-c.d://x",
]

_HOST_PIECES = [
  "example", "se", "com", "a", "b", "xn--", "xn--rksmrgs-5wao1o", "räksmörgås", "Ä", "ß", "☃", "ש", "א", "1", "0", "255", "256", "0x10", "0x",
  "09", "077", "", " ", "%20", "%41", "%2e", "%", "<", ">", "^", "|", "_", "-", "\u200c", "\u200d", "\u0301", "\u00ad", "\ufeff", "ＡＢ", "\u3002",
  "é", "\u0627", "\u0660", "١", "日本", "\U0001f600", "\x7f", "\x01", "*", "~", "!", "'", "&", "=", "+", ",", ";", "(", ")", "$",
]


def url_cases(rng: random.Random, n: int) -> list[str]:
  out = list(_FIXED_URLS)
  for _ in range(n):
    scheme = rng.choice(["https", "https", "https", "HTTPS", "http", "foo", "file", "ws"])
    slashes = rng.choice(["//", "//", "/", "", "\\\\", "///"])
    userinfo = rng.choice(["", "", "", "u@", "u:p@", "@", "a@b@"])
    labels = [rng.choice(_HOST_PIECES) + rng.choice(["", "", rng.choice(_HOST_PIECES)]) for _ in range(rng.randint(1, 4))]
    host = ".".join(labels)
    if rng.random() < 0.1:
      host = "[" + rng.choice(["::1", "1::", "::", "1:2:3:4:5:6:7:8", "::1.2.3.4", "::1.2.3", "fe80::1%25en0", "g::", "1:::2"]) + rng.choice(["]", "]", ""])
    if rng.random() < 0.1:
      host = ".".join(str(rng.choice([0, 1, 255, 256, 4294967295, 0x7F, "0x7f", "010", "08", ""])) for _ in range(rng.randint(1, 5)))
    port = rng.choice(["", "", "", ":", ":443", ":65536", ":8a", ":0"])
    tail = rng.choice(["", "", "/", "/p?q#f", "?x", "#y", "\\p"])
    out.append(f"{scheme}:{slashes}{userinfo}{host}{port}{tail}")
  return out


# ── Request bodies ──────────────────────────────────────────────────────────────────────────────────────────

_UUID = "8b7a9f3e-1d2c-4b5a-9e8f-7d6c5b4a3e2d"
_POOL: list[object] = [
  "", 0, "x", None, [], {}, -1.5, "2025-01-01", _UUID, True, [{}], {"a": ""}, 1, 25, "1930", "SEK", "  ", 2.5, "2025-02-30",
  [{"account_number": "1930", "debit_amount": 1}], ["a@b.se"], [_UUID], "a" * 300, 100000, "\ufeff", "rot", "manual",
]  # fmt: skip


def issue_cases(rng: random.Random, shapes: dict[str, list[str]]) -> list[dict[str, object]]:
  """The hand-written cases (schema_issue_cases.json), then for every object schema: no keys, every key set to one
  value of each JSON type, and twelve bodies drawn from a pool of near-miss values."""
  out = json.loads(CASES.read_text())
  for name, keys in sorted(shapes.items()):
    out.append({"schema": name, "body": {}})
    for fill in ("", None, 0, "x" * 3000, -1, True, [], "2025-13-45"):
      out.append({"schema": name, "body": dict.fromkeys(keys, fill)})
    for _ in range(12):
      out.append({"schema": name, "body": {k: rng.choice(_POOL) for k in keys if rng.random() < 0.8}})
  return out


# ── Near-valid bodies ───────────────────────────────────────────────────────────────────────────────────────

# Where nearValid's repair from {} does not reach an accepted body: the start it repairs from instead.
_SEEDS: dict[str, object] = {
  "CreateEmployeeRecurringLineSchema": {"item_type": "gross_deduction_pension", "description": "Test", "amount": -1, "valid_from": "2025-01-15"},
  "CreateEmployeeSchema": {
    "first_name": "Test", "last_name": "Test", "personnummer": "199001011234", "employment_start": "2025-01-15",
    "monthly_salary": 30000, "tax_table_number": 33, "tax_municipality": "Stockholm",
  },
  "CreateExpenseClaimSchema": {"description": "Test", "expense_date": "2025-01-15", "amount": 1, "expense_account": "5410"},
  "CustomerImportExecuteSchema": {"rows": [{}], "update_duplicates": True},
  "SupplierImportExecuteSchema": {"rows": [{}], "update_duplicates": True},
  "MatchBatchSchema": {"allocations": [{"kind": "customer_invoice", "invoice_id": _UUID, "amount": 1}]},
  "RotRutBeslutFileSchema": {"version": "Test", "utforare": "199001011234", "beslut": [{}]},
  "SkattekontoFileExecuteSchema": {
    "rows": [{"transaktionsdatum": "2025-01-15", "transaktionstext": "Test", "belopp": 1}], "filename": "Test",
    "file_hash": "0" * 64, "variant": "csv",
  },
}  # fmt: skip

# Values at the edges Zod checks and the port has to meet: the safe-integer range of .int() (2**53 - 1 and past
# it, where JSON.parse already rounds), a number too large for an int64, a fraction, and the strings a failed
# format check still hands to the object's refinements (Number('') is 0, Number('x x x ') is NaN). The impossible
# date lies in 2000: OpeningBalances reads cutover_date's year against the clock, and 2000 fails that in any year.
_NUMBER_EDGES: list[object] = [9007199254740991, 9007199254740992, 9007199254740993, -9007199254740992, 1e21, -1e300, 2.5, -1]
_STRING_EDGES: list[object] = ["", "  ", "x x x ", "2000-02-30", "9007199254740993"]
_DELETE = object()


def _leaves(value: object, path: tuple[object, ...] = ()) -> list[tuple[tuple[object, ...], object]]:
  if isinstance(value, dict):
    return [leaf for k, v in value.items() for leaf in _leaves(v, (*path, k))] or [(path, value)]
  if isinstance(value, list):
    return [leaf for i, v in enumerate(value) for leaf in _leaves(v, (*path, i))] or [(path, value)]
  return [(path, value)]


def _set(body: object, path: tuple[object, ...], value: object) -> object:
  head, rest = path[0], path[1:]
  if isinstance(body, dict):
    out = dict(body)
    if value is _DELETE and not rest:
      del out[head]
    else:
      out[head] = _set(out[head], rest, value) if rest else value
    return out
  assert isinstance(body, list) and isinstance(head, int)
  items = list(body)
  if value is _DELETE and not rest:
    del items[head]
  else:
    items[head] = _set(items[head], rest, value) if rest else value
  return items


def near_valid_cases(bases: dict[str, object]) -> list[dict[str, object]]:
  """For every schema, the body nearValid found (accepted, or the closest it got) and each one-leaf mutation of it:
  number leaves to _NUMBER_EDGES, string leaves to _STRING_EDGES, every leaf to null and removed."""
  out: list[dict[str, object]] = []
  for name, base in sorted(bases.items()):
    out.append({"schema": name, "body": base})
    for path, leaf in _leaves(base):
      if not path:
        continue
      if isinstance(leaf, bool):
        edges: list[object] = []
      elif isinstance(leaf, int | float):
        edges = _NUMBER_EDGES
      elif isinstance(leaf, str):
        edges = _STRING_EDGES
      else:
        edges = []
      for edge in [*edges, None, _DELETE]:
        if edge is not _DELETE and edge == leaf and type(edge) is type(leaf):
          continue
        out.append({"schema": name, "body": _set(base, path, edge)})
  return out


def _stable(body: object) -> object:
  """A body whose outcome cannot change with the clock: OpeningBalances' cutover_date must lie in this or last
  year, so a found cutover_date becomes one that fails that check in every year."""
  if isinstance(body, dict):
    return {k: ("2000-01-01" if k == "cutover_date" and isinstance(v, str) else _stable(v)) for k, v in body.items()}
  if isinstance(body, list):
    return [_stable(v) for v in body]
  return body


# ── Recording ───────────────────────────────────────────────────────────────────────────────────────────────


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), "parity:schemas_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  PLATFORM.mkdir(exist_ok=True)
  urls = url_cases(rng, 6000)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("jsTrim", [[s] for s in trim_cases()], PLATFORM / "js_trim.expected.json.gz", t)
    record("httpsUrl", [[u] for u in urls], PLATFORM / "https_url.expected.json.gz", t)
    record("zodUrl", [[u] for u in urls], PLATFORM / "zod_url.expected.json.gz", t)
    record("ownerConstants", [[]], PLATFORM / "owner_constants.expected.json.gz", t)
    shapes_file = PLATFORM / "schema_shapes.expected.json.gz"
    record("shapeKeys", [[]], shapes_file, t)
    shapes = json.loads(gzip.decompress(shapes_file.read_bytes()))["cases"][0]["result"]
    bodies = issue_cases(rng, shapes)
    record("zodIssues", [[c["schema"], json.dumps(c["body"], ensure_ascii=False)] for c in bodies], PLATFORM / "schema_issues.expected.json.gz", t)
    found_file = t / "near_valid.json"
    record("nearValid", [[name, json.dumps(_SEEDS.get(name, {}))] for name in sorted(shapes)], found_file, t)
    found = json.loads(found_file.read_text())["cases"]
    bases = {c["args"][0]: _stable(json.loads(c["result"]["body"])) for c in found}
    near = near_valid_cases(bases)
    record("zodIssues", [[c["schema"], json.dumps(c["body"], ensure_ascii=False)] for c in near], PLATFORM / "schema_near_valid.expected.json.gz", t)


if __name__ == "__main__":
  main()
