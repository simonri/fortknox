"""Re-record the money and öresavrundning parity fixtures from Accounted (PLAN §4.3, §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_money.py                    # writes the *.expected.json.gz files

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte. Each
value set mixes 100k random amounts with the edges that break naive ports: exact .xx5 ties at every magnitude and
both signs, the doubles either side of them, x*100 landing on 0.49999999999999994 or odd integers past 2^52 (where
`floor(v + 0.5)` and `Math.round` part), signed zero, sub-öre negatives, huge and non-finite values.
"""

import json
import math
import random
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PARITY = HERE.parents[3] / "services/api/src/api/tests/parity"
PLATFORM = PARITY / "platform"  # src/lib/money.ts and inline idioms belong to the platform module
BOOKKEEPING = PARITY / "bookkeeping"
SEED = 20261115
N_VALUES = 100_000
N_PAIRS = 30_000


def encode(x: float | str) -> object:
  """A double as run.mjs reads it: plain JSON for finite non-zero values, tagged for -0, 0, NaN and ±Infinity."""
  if isinstance(x, str):
    return x
  if math.isnan(x):
    return {"$num": "NaN"}
  if math.isinf(x):
    return {"$num": "Infinity" if x > 0 else "-Infinity"}
  if x == 0:
    return {"$num": "-0" if math.copysign(1, x) < 0 else "0"}
  return x


def _neighbours(x: float, steps: int) -> list[float]:
  out, lo, hi = [x], x, x
  for _ in range(steps):
    lo, hi = math.nextafter(lo, -math.inf), math.nextafter(hi, math.inf)
    out += [lo, hi]
  return out


def edge_values() -> list[float]:
  edges: list[float] = [0.0, -0.0, math.nan, math.inf, -math.inf, 5e-324, -5e-324, 2.2250738585072014e-308, 1.7976931348623157e308, -1.7976931348623157e308]
  # Sub-öre amounts, where Math.round(-0.4) is -0 and the 0.5 boundary sits.
  for v in (0.001, 0.004, 0.0049, 0.005, 0.0051, 0.006, 0.009, 0.01, 0.015, 0.025, 0.045, 0.095, 0.1, 0.5, 0.995):
    edges += [v, -v]
  # The doubles around ±0.005: x*100 lands on 0.49999999999999994, 0.5 and 0.5000000000000001.
  for t in (0.005, -0.005, 0.015, -0.015, 1.005, -1.005, 2.675, -2.675, 10.075, -10.075):
    edges += _neighbours(t, 40)
  # Exact .xx5 ties at every magnitude and both signs.
  for whole in (0, 1, 2, 9, 10, 99, 100, 1000, 12345, 999_999, 1_000_000, 123_456_789, 10**9, 10**12, 10**13):
    for cents in range(100):
      tie = float(f"{whole}.{cents:02d}5")
      edges += [tie, -tie]
  # Large amounts: x*100 near 2^52 and 2^53, where +0.5 rounds to even, plus Number.MAX_SAFE_INTEGER and friends.
  for k in (2**52, 2**53, 10**15, 10**16):
    for d in range(-6, 7):
      edges += [(k + d) / 100, -(k + d) / 100, float(k + d), -float(k + d)]
  edges += [45035996273704.97, 45035996273704.98, 90071992547409.91, 9007199254740991.0, 9007199254740993.0, 1e20, 1e21, 1e22, 1e300, 123456789012.345]
  # Float drift a real sum produces.
  edges += [0.1 + 0.2, 0.3, 1.1 * 3, 0.07 * 100, 1234.56 - 1234, 1000.99 - 1000, 19.99 * 3, 0.615 * 100, 8.675, 1.45 * 1.25]
  return edges


def random_values(rng: random.Random, n: int) -> list[float]:
  out: list[float] = []
  while len(out) < n:
    sign = -1 if rng.random() < 0.3 else 1
    kind = rng.randrange(7)
    if kind == 0:  # an amount in öre
      v = rng.randint(0, 10**11) / 100
    elif kind == 1:  # three decimals: the half-öre boundaries
      v = rng.randint(0, 10**10) / 1000
    elif kind == 2:  # four decimals: unit prices
      v = rng.randint(0, 10**9) / 10000
    elif kind == 3:  # any double, log-uniform from a micro-öre to a quadrillion
      v = 10 ** rng.uniform(-6, 15)
    elif kind == 4:  # quantity times unit price
      v = (rng.randint(1, 10**4) / 100) * (rng.randint(1, 10**7) / 100)
    elif kind == 5:  # VAT on an amount
      v = (rng.randint(1, 10**9) / 100) * rng.choice((0.25, 0.12, 0.06, 0.2, 0.8, 1.25))
    else:  # a sum of lines
      v = sum(rng.randint(1, 10**6) / 100 for _ in range(rng.randint(2, 6)))
    out.append(sign * v)
  return out


def settlement_pairs(rng: random.Random, n: int) -> list[list[float]]:
  pairs: list[list[float]] = [
    [1234.56, 1234.0],
    [1234.56, 1235.0],
    [1000.99, 1000.0],
    [1234.56, 1234.56],
    [1001.0, 1000.0],
    [1000.0, 1001.0],
    [1234.56, 1200.0],
    [0.1 + 0.2, 0.3],
    [0.0, 0.0],
    [-0.0, 0.0],
    [0.995, 0.0],
    [0.005, 0.0],
    [-0.005, 0.0],
    [1.005, 1.0],
    [10.075, 10.0],
    [100.5, 100.0],
    [100.5, 101.0],
    [-100.5, -100.0],
    [1e15 + 0.25, 1e15],
  ]
  while len(pairs) < n:
    owed = rng.randint(-(10**6), 10**9) / 100 if rng.random() < 0.8 else rng.uniform(-1e5, 1e7)
    k = rng.randrange(8)
    if k == 0:
      bank = float(round(owed))
    elif k == 1:
      bank = float(math.floor(owed))
    elif k == 2:
      bank = float(math.ceil(owed))
    elif k == 3:
      bank = owed
    elif k == 4:
      bank = owed + rng.choice((1, -1, 0.99, -0.99, 1.01, -1.01, 0.995, -0.995, 1.005, -1.005))
    elif k == 5:
      bank = owed + rng.randint(-150, 150) / 100
    elif k == 6:
      bank = owed + rng.uniform(-0.006, 0.006)  # float drift
    else:
      bank = sum(owed / 4 for _ in range(4))
    pairs.append([owed, bank])
  return pairs


def rounding_lines() -> list[list[object]]:
  cases: list[list[object]] = []
  for cents in range(-99, 100):
    for side in ("customer", "supplier"):
      cases.append([cents / 100, side])
  for r in (0.1 + 0.2, 0.0, -0.0, 0.005, -0.995):
    for side in ("customer", "supplier"):
      cases.append([r, side])
  return cases


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [encode(a) for a in args]} for args in cases]}))  # type: ignore[arg-type]
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  values = edge_values()
  values += random_values(rng, N_VALUES - len(values))
  pairs = settlement_pairs(rng, N_PAIRS)
  PLATFORM.mkdir(exist_ok=True)
  BOOKKEEPING.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    singles: list[list[object]] = [[v] for v in values]
    record("parity:idioms.ts", "mathRound2", singles, PLATFORM / "js_round2.expected.json.gz", t)
    record("src/lib/money.ts", "roundOre", singles, PLATFORM / "round_ore.expected.json.gz", t)
    record("src/lib/bookkeeping/ore-rounding.ts", "oreSettlementResidual", pairs, BOOKKEEPING / "ore_settlement_residual.expected.json.gz", t)  # type: ignore[arg-type]
    record("src/lib/bookkeeping/ore-rounding.ts", "oreRoundingLine", rounding_lines(), BOOKKEEPING / "ore_rounding_line.expected.json.gz", t)


if __name__ == "__main__":
  sys.exit(main())
