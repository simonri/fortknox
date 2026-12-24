"""Re-record the document VAT parity fixtures from Accounted's src/lib/vat/document-vat.ts (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_vat_document_vat.py       # writes the *.expected.json.gz files

- `allocate_document_vat`: allocateDocumentVat over the figures of its TS suite, one case per mismatch reason and
  fallback, and seeded documents: lines from a few öre to thousands of kronor, both signs, mixed rates and overrides,
  without stated VAT and with stated VAT near the summed base, far from it, for missing, extra and repeated rates.
- `stated_vat_tolerance`: statedVatTolerance around every step of its half öre per line, the floor and the 2 kr cap.

The recorder stops if a mismatch reason or a source is not among the results. The inputs are
seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import gzip
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/vat"
MODULE = "src/lib/vat/document-vat.ts"
SEED = 20261224
REASONS = {"outside_tolerance", "rate_not_on_lines", "rate_missing", "rate_has_overrides", "duplicate_rate", "cannot_spread"}
SOURCES = {"computed", "stated", "overrides"}

type Case = dict[str, list[Any]]


def _line(total: float, rate: float, **extra: Any) -> dict[str, Any]:
  return {"lineTotal": total, "rate": rate, **extra}


def _stated(*pairs: tuple[float, float]) -> list[dict[str, float]]:
  return [{"rate": rate, "vatAmount": vat} for rate, vat in pairs]


SF_CE = [_line(17564.15, 0.25), _line(-2107.7, 0.25)]
TWO_RATES = [_line(100, 0.25), _line(100, 0.12)]
TINY = [_line(0.02, 0.25), _line(0.02, 0.25)]
FIXED: list[Case] = [
  {"args": [[]]},
  {"args": [[], _stated((0.25, 1))]},
  {"args": [SF_CE]},
  {"args": [SF_CE, None]},
  {"args": [SF_CE, []]},
  {"args": [SF_CE, _stated((0.25, 3864.12))]},
  {"args": [SF_CE, _stated((0.25, 3864.2))]},
  {"args": [[_line(9.98, 0.25)] * 120]},
  {"args": [[_line(9.98, 0.25)] * 120, _stated((0.25, 300))]},
  {"args": [[_line(9.98, 0.25)] * 120, _stated((0.25, 300.01))]},
  {"args": [[_line(0.25, 0.06)]]},
  {"args": [[_line(12.5, 0.12), _line(10.75, 0.06), _line(10.75, 0.06)]]},
  {"args": [[_line(100, 0.06), _line(200, 0.25), _line(50, 0)]]},
  {"args": [[_line(-4.4, 0.25), _line(-440.93, 0.25), _line(-1046.95, 0.25)]]},
  {"args": [[_line(0.1, 0.25), _line(0.3, 0.25), _line(0.1, 0.25)]]},
  {"args": [[_line(0.1, 0.25), _line(0.1, 0.25)]]},
  {"args": [[_line(1000, 0.25, overrideVat=120), _line(9.98, 0.25), _line(9.98, 0.25)]]},
  {"args": [[_line(100, 0.25, overrideVat=24.99)]]},
  {"args": [[_line(100, 0.25, overrideVat=0)]]},
  {"args": [[_line(100, 0.25, overrideVat=None)]]},
  # The lines cannot take the spread: computed VAT falls back to each line's own rounding, stated VAT is refused.
  {"args": [TINY]},
  {"args": [[_line(-0.03, 0.25), _line(-0.03, 0.25)]]},
  {"args": [TINY, _stated((0.25, 0.01))]},
  {"args": [TINY, _stated((0.25, 0.02))]},
  {"args": [TINY, _stated((0.25, 0))]},
  {"args": [TWO_RATES, _stated((0.06, 6), (0.25, 25), (0.12, 12))]},
  {"args": [TWO_RATES, _stated((0.25, 25))]},
  {"args": [TWO_RATES, _stated((0.12, 12))]},
  {"args": [TWO_RATES, _stated((0.25, 25), (0.25, 25), (0.12, 12))]},
  {"args": [[_line(100, 0.25, overrideVat=20), _line(1, 0.25)], _stated((0.25, 20.25))]},
  {"args": [[_line(100, 0.25, overrideVat=25)], _stated((0.25, 25))]},
  {"args": [[_line(100, 0)], _stated((0, 0))]},
  {"args": [[_line(100, 0)], _stated((0, 1))]},
  {"args": [[_line(100, 0.25)], _stated((0, 0))]},
]


def _ore(amount: float) -> float:
  return round(amount, 2) + 0.0  # never -0, which no document states


def _amount(rng: random.Random) -> float:
  size = rng.choice([0.05, 0.5, 20, 500, 20000])
  amount = round(rng.uniform(-size / 3, size), 2)
  return amount or 0.01


def _document(rng: random.Random) -> list[dict[str, Any]]:
  rates = rng.sample([0.25, 0.12, 0.06, 0], rng.choice([1, 1, 2, 3]))
  overrides = rng.random() < 0.15
  repeated = _amount(rng) if rng.random() < 0.3 else None
  lines = []
  for _ in range(rng.choice([1, 2, 3, 5, 8, 15, 40])):
    line = _line(_amount(rng) if repeated is None else repeated, rng.choice(rates))
    if overrides and rng.random() < 0.4:
      line["overrideVat"] = rng.choice([None, 0, _ore(line["lineTotal"] * line["rate"] + rng.choice([0, 0.01, -0.01, 1]))])
    lines.append(line)
  return lines


def _stated_for(rng: random.Random, lines: list[dict[str, Any]]) -> list[dict[str, float]]:
  stated = []
  for rate in {line["rate"]: None for line in lines}:
    own = [line for line in lines if line["rate"] == rate]
    if rate == 0:
      if rng.random() < 0.5:
        stated.append({"rate": 0, "vatAmount": rng.choice([0, 0, 0, 0.01])})
      continue
    if rng.random() < 0.08:
      continue
    drift = rng.choice([0, 0, 0.01, -0.01, 0.01 * rng.randint(-len(own), len(own))])
    base = sum(line["lineTotal"] for line in own)
    per_line = sum(round(line["lineTotal"] * rate, 2) for line in own)
    stated.append({"rate": rate, "vatAmount": _ore(rng.choice([base * rate + drift, per_line]))})
  if rng.random() < 0.05:
    stated.append({"rate": rng.choice([0.25, 0.12, 0.06]), "vatAmount": 1})
  rng.shuffle(stated)
  return stated


def allocation_cases(rng: random.Random) -> list[Case]:
  cases = list(FIXED)
  for _ in range(2000):
    lines = _document(rng)
    cases.append({"args": [lines]} if rng.random() < 0.4 else {"args": [lines, _stated_for(rng, lines)]})
  return cases


def tolerance_cases() -> list[Case]:
  return [{"args": [n]} for n in [*range(13), 119, 120, 121, 398, 399, 400, 401, 402, 10_000]]


def record(export: str, cases: list[Case], name: str) -> list[Any]:
  out = OUT / f"{name}.expected.json.gz"
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), MODULE, export, f.name, "--out", str(out)], check=True)
  return [case["result"] for case in json.loads(gzip.decompress(out.read_bytes()))["cases"]]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  results = record("allocateDocumentVat", allocation_cases(random.Random(SEED)), "allocate_document_vat")
  missing = REASONS - {r["details"]["reason"] for r in results if not r["ok"]}
  missing |= SOURCES - {rate["source"] for r in results if r["ok"] for rate in r["byRate"]}
  if missing:
    raise SystemExit(f"no recorded case has {sorted(missing)}")
  record("statedVatTolerance", tolerance_cases(), "stated_vat_tolerance")


if __name__ == "__main__":
  sys.exit(main())
