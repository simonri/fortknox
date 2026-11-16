"""Re-record the events module's parity fixtures (events.api.01) from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                      # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_events.py   # writes the *.expected.json.gz files

| Fixture                                      | TS (parity:events_oracle.ts)                   | Python                                        |
| -------------------------------------------- | ---------------------------------------------- | --------------------------------------------- |
| events/owner_values.expected.json.gz         | ownerValues (API_V1_VERSION, QVALIA_PROVIDER)  | the owner packages' copied values (ruling 1)  |
| events/qvalia_api_error.expected.json.gz     | qvaliaApiError (one per kind and option set)   | api.invoices.service.QvaliaApiError (stub)    |
| events/api_key_validated.expected.json.gz    | apiKeyValidatedShape (validateApiKey's success)| api.auth.service.ApiKeyValidated (stub)       |
| events/api_key_refused.expected.json.gz      | apiKeyRefusedShape (validateApiKey's refusal)  | api.auth.service.ApiKeyRefused (stub)         |
| events/api_key_mode.expected.json.gz         | apiKeyModeValues (ApiKeyMode's literals)       | api.auth.service.ApiKeyMode (stub)            |
| events/url_path_search.expected.json.gz      | urlPathSearch (new URL(u).pathname + search)   | api.common.whatwg_url.url_pathname/url_search |
| events/webhook_verification_response_fields.expected.json.gz | webhookVerificationResponseFields (WEBHOOK_VERIFICATION_RESPONSE_FIELDS: key order, enum options, each field schema over the probes) | api.webhooks.verification.WebhookVerificationResponseFields |

The URL inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
EVENTS = HERE.parents[3] / "services/api/src/api/tests/parity/events"
SEED = 20261115

_KINDS = ["rejected", "duplicate", "auth", "rate_limited", "unavailable", "network", "protocol", "shape"]

_FIXED_URLS = [
  "https://h.example/a\\b?x=1",
  "https://h.example",
  "https://h.example?",
  "https://h.example/?",
  "https://h.example#f",
  "https://h.example/a/../..",
  "https://h.example/a/%2E%2e/b/./c/.",
  "https://h.example/a/%2e",
  "https://h.example/a/.%2E/",
  "https://h.example/ä b\"<>^`{}|?q=ä '\"<>`{}|^#frag",
  "https://h.example/%zz%?%zz%",
  "https://h.example:8443/x/y/?a=b&c=d",
  "  https://h.example/a\tb\nc?d\re  ",
  "https:h.example/x",
  "https:\\\\h.example\\x\\y",
  "HTTPS://H.EXAMPLE/X?Y",
  "https://u:p@h.example/a@b?c@d",
  "https://[::1]/x",
  "https://0x01010101/a",
  "https://h.example/\ud800?\udfff",
  "https://h.example/😀?😀",
  "https://h.example/[x]?[y]",
  "https://h.example/a?b?c",
  "https://h.example/..%2f../x",
  "https:///",
  "https://",
  "https://h.example:99999/",
  "wss://h.example/a\\b",
  "http://h.example/./",
  "ftp://h.example/a/..",
]

_SEGMENTS = [
  "a", "b", "", ".", "..", "%2e", "%2E", ".%2e", "%2e.", "%2E%2E", "...", "a.b", "ä", "😀", " ", "\"", "<", ">", "^",
  "`", "{", "}", "|", "'", "%", "%zz", "%41", "[", "]", "@", ":", ";", "=", "&", "+", "~", "\t", "\x01", "\x7f", "\ud800",
]  # fmt: skip
_QUERY = ["", "x=1", "a=b&c=d", "ä", " ", "'", "\"", "<>", "`{}|^", "?", "%", "%zz", "\\", "/..", "😀", "\x00", "\x7f"]


def url_cases(rng: random.Random, n: int) -> list[str]:
  out = list(_FIXED_URLS)
  for _ in range(n):
    scheme = rng.choice(["https", "https", "https", "HTTPS", "http", "ws", "wss", "ftp"])
    slashes = rng.choice(["//", "//", "//", "/", "", "\\\\", "///"])
    host = rng.choice(["h.example", "h.example", "H.Example", "1.1.1.1", "[::1]", "xn--blbr-noae.se", "a b", ""])
    port = rng.choice(["", "", "", ":443", ":8443", ":x"])
    path = "".join(rng.choice(["/", "/", "/", "\\"]) + rng.choice(_SEGMENTS) for _ in range(rng.randint(0, 5)))
    query = rng.choice(["", "", "?"]) + (rng.choice(_QUERY) + rng.choice(_QUERY) if rng.random() < 0.6 else "")
    if query and not query.startswith("?"):
      query = "?" + query
    fragment = rng.choice(["", "", "#f", "#a?b/c"])
    out.append(f"{scheme}:{slashes}{host}{port}{path}{query}{fragment}")
  return out


# Values a webhook read could carry in each verification field: None is null, the tag is the key left out.
RESPONSE_FIELD_PROBES: list[object] = [
  "verified", "pending", "grace_period", "paused", "Verified", "other", "", "2026-10-01T10:00:00.000Z", None,
  {"$undefined": True}, 0, 3, -1, 1.0, 1.5, 9007199254740991, 9007199254740992, "3", True, False, [], {},
]  # fmt: skip


def qvalia_cases() -> list[list[object]]:
  out: list[list[object]] = []
  for kind in _KINDS:
    out.append([kind, f"Qvalia {kind}"])
    out.append([kind, "Qvalia said no", {"httpStatus": 422, "detail": "bad document"}])
    out.append([kind, "", {"httpStatus": None, "detail": None}])
  return out


def record(export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), "parity:events_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  EVENTS.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("ownerValues", [[]], EVENTS / "owner_values.expected.json.gz", t)
    record("qvaliaApiError", qvalia_cases(), EVENTS / "qvalia_api_error.expected.json.gz", t)
    record("apiKeyValidatedShape", [[]], EVENTS / "api_key_validated.expected.json.gz", t)
    record("apiKeyRefusedShape", [[]], EVENTS / "api_key_refused.expected.json.gz", t)
    record("apiKeyModeValues", [[]], EVENTS / "api_key_mode.expected.json.gz", t)
    record(
      "webhookVerificationResponseFields",
      [[RESPONSE_FIELD_PROBES]],
      EVENTS / "webhook_verification_response_fields.expected.json.gz",
      t,
    )
    record("urlPathSearch", [[u] for u in url_cases(rng, 5000)], EVENTS / "url_path_search.expected.json.gz", t)


if __name__ == "__main__":
  main()
