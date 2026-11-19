"""Re-record banking.api.07's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_api07.py

Covers:
- categorize-core.ts' buildDuplicateBookingClaim, the Swedish claim text of the duplicate-guard refusal (sv-SE
  toLocaleString with two decimals over awkward magnitudes: half-öre products, -0, 1e-7, 10^12; each of the three
  branches; null/undefined currencies);
- external-id.ts' normalizeImportedDescription (JS trim over U+FEFF, U+00A0, U+001C-U+001F, U+0085, the 'Unknown'
  sentinel), contentBucketKey (numbers and numeric strings) and descriptionsBridge (JS `\\s` stripping, prefixes,
  blanks), ported early for the bank-import duplicate preview;
- direct-booking.ts' booksWithoutReview over the source x rule_mode x seen_count x confidence grid.
Seeded: a re-record against the same Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
CORE = "src/lib/transactions/categorize-core.ts"
EXTERNAL_ID = "src/lib/transactions/external-id.ts"
DIRECT = "src/lib/transactions/direct-booking.ts"
SEED = 20261119

AMOUNTS: list[float] = [0, -0.0, 1, -1, 0.005, 1.005, 2.675, 19.995, 0.1 + 0.2, 1616, -1616, 11500.5, 98565, -8570.87, 1e-7, 123456789.125, 1e12, -999999.995]
WHITESPACE = ["", " ", "\t", "\n", " ", "﻿", "\u001c", "\u001f", "\u0085", " ", "　", "​", "\r\n"]
WORDS = ["ICA Maxi Solna", "TIC", "TIC  BG 0000005786439 Bg-bet. via internet", "UTBETALNING", "Unknown", "unknown", "UNKNOWN", "Coffee", "BaByliss URSPRUNGLIGT"]


def _claim_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for amount in AMOUNTS:
    for verified in (True, False):
      cases.append([{"amount": amount, "currency": None, "amount_in_currency": None, "amount_verified": verified}, "EUR"])
    cases.append([{"amount": None, "currency": "EUR", "amount_in_currency": amount, "amount_verified": False}, "EUR"])
  cases.append([{"amount": None, "currency": "USD", "amount_in_currency": None, "amount_verified": False}, None])
  cases.append([{"amount": 100, "currency": None, "amount_in_currency": None, "amount_verified": False}, None])
  for _ in range(600):
    amount = rng.choice([round(rng.uniform(-1e6, 1e6), rng.randrange(0, 4)), rng.randrange(-10**7, 10**7) / 100])
    kind = rng.randrange(3)
    if kind == 0:
      dup = {"amount": None, "currency": rng.choice(["EUR", "USD", "NOK"]), "amount_in_currency": amount, "amount_verified": False}
    else:
      dup = {"amount": amount, "currency": None, "amount_in_currency": None, "amount_verified": kind == 1}
    cases.append([dup, rng.choice(["EUR", "USD", "SEK"])])
  return cases


def _texts(rng: random.Random) -> list[object]:
  texts: list[object] = [None, *WHITESPACE, *WORDS]
  for _ in range(400):
    parts = [rng.choice(WHITESPACE + WORDS + ["a", "B", "Å"]) for _ in range(rng.randrange(1, 5))]
    texts.append("".join(parts))
  return texts


def _bridge_cases(rng: random.Random) -> list[list[object]]:
  texts = _texts(rng)
  cases: list[list[object]] = [[a, b] for a in texts[:40] for b in texts[:40]]
  for _ in range(1500):
    a = rng.choice(texts)
    b = rng.choice(texts) if rng.random() < 0.5 else (a or "") + rng.choice(WHITESPACE + WORDS)
    cases.append([a, b])
  return cases


def _bucket_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [["2024-06-15", a] for a in [*AMOUNTS, "-250.00", "250", " 12.50 ", "", "abc", "-0"]]
  for _ in range(500):
    cases.append([rng.choice(["2024-06-15", "2026-03-30"]), rng.choice([rng.randrange(-10**6, 10**6) / 100, f"{rng.randrange(-10**6, 10**6) / 100:.2f}"])])
  return cases


def _direct_cases() -> list[list[object]]:
  cases: list[list[object]] = []
  for source in ("rule", "counterparty", "assistant", "recent", "catalog", "manual"):
    for rule_own in (True, False, None):
      for requires_review in (True, False, None):
        cases.append([{"source": source, "confidence": 0.9, "rule_own": rule_own, "rule_requires_review": requires_review}])
    for mode in ("auto", "propose", "proposed", "paused", None):
      for seen in (None, 0, 2, 3, 9):
        cases.append([{"source": source, "confidence": 0.9, "rule_mode": mode, "seen_count": seen}])
    for confidence in (0.0, 0.5, 0.79, 0.8, 0.85, 1):
      for has_underlag in (True, False, None):
        cases.append([{"source": source, "confidence": confidence, "has_underlag": has_underlag}])
  return cases


def _record(module: str, export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(BANKING / out)], check=True)


def _signed(cases: list[list[object]]) -> list[list[object]]:
  """-0.0 tagged as the encoding asks."""

  def tag(v: object) -> object:
    if isinstance(v, float) and v == 0 and str(v).startswith("-"):
      return {"$num": "-0"}
    if isinstance(v, dict):
      return {k: tag(x) for k, x in v.items()}
    if isinstance(v, list):
      return [tag(x) for x in v]
    return v

  return [tag(c) for c in cases]  # type: ignore[misc]


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  _record(CORE, "buildDuplicateBookingClaim", _signed(_claim_cases(rng)), "duplicate_booking_claim.expected.json.gz")
  _record(EXTERNAL_ID, "normalizeImportedDescription", [[t] for t in _texts(rng)], "normalize_imported_description.expected.json.gz")
  _record(EXTERNAL_ID, "contentBucketKey", _signed(_bucket_cases(rng)), "content_bucket_key.expected.json.gz")
  _record(EXTERNAL_ID, "descriptionsBridge", _bridge_cases(rng), "descriptions_bridge.expected.json.gz")
  _record(DIRECT, "booksWithoutReview", _direct_cases(), "books_without_review.expected.json.gz")


if __name__ == "__main__":
  main()
