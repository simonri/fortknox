"""Re-record bookkeeping.api.01's parity fixtures for its early ports (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api01.py      # writes the *.expected.json.gz files

Covers the pure money outputs bookkeeping.api.01 ported early for the year-end close and the kontantmetoden cut-off:
opening-balance-split.ts' buildOpeningBalanceLines over seeded trial balances (nets around the half-öre tolerance,
double drift, 26xx accounts whose object parts are ignored, object parts that over- or under-run the total, object
balances on accounts the rows lack) through bookkeeping_api01_oracle.ts; kontantmetod-cutoff.ts' distributeOre (the
öre largest-remainder split: negative totals, all-zero and negative weights, ties) over seeded totals and weights;
and invoice-accounts.ts' getRevenueAccount over every treatment, form and `{ goods }` option. The inputs are
seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import itertools
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

ORACLE = "parity:bookkeeping_api01_oracle.ts"
CUTOFF = "src/lib/core/bookkeeping/kontantmetod-cutoff.ts"
ACCOUNTS = "src/lib/bookkeeping/invoice-accounts.ts"
SEED = 20261117

BALANCE_ACCOUNTS = ("1510", "1930", "1220", "2440", "2081", "2099", "2611", "2641", "2650", "1630", "2893")
NETS = (0, 0.004, -0.004, 0.005, -0.005, 0.0049, 0.0051, 0.1 + 0.2, -(0.1 + 0.2), 1.005, 99.995, 42_500.25, -42_500.25, 125_000, 1e-9)
BAGS = ({"6": "P1"}, {"6": "P2"}, {"6": "P1", "1": "K1"}, {"1": "K1"})


def _net(rng: random.Random) -> float:
  return rng.choice((*NETS, round(rng.uniform(-250_000, 250_000), rng.choice((0, 2, 3)))))


def _parts(rng: random.Random, total: float) -> list[dict[str, object]]:
  parts = []
  for bag in rng.sample(BAGS, rng.choice((1, 1, 2, 3))):
    share = rng.choice((total / 2, total / 3, total, -total / 4, 0.004, 0.005, round(rng.uniform(-5000, 5000), 2)))
    parts.append({"dimensions": bag, "amount": share})
  return parts


def _opening_case(rng: random.Random) -> list[object]:
  accounts = []
  objects: list[list[object]] = []
  for number in rng.sample(BALANCE_ACCOUNTS, rng.choice((0, 1, 2, 3, 5))):
    net = _net(rng)
    accounts.append({"account_number": number, "account_name": f"Konto {number}", "net": net})
    if rng.random() < 0.5:
      objects.append([number, _parts(rng, net)])
  if rng.random() < 0.2:
    # An object balance on an account the rows lack (the defensive second loop).
    missing = rng.choice(("1460", "2615", "1790"))
    objects.append([missing, _parts(rng, _net(rng))])
  if rng.random() < 0.1:
    objects.append(["1931", []])
  return [accounts, objects]


def _weights(rng: random.Random) -> list[float]:
  n = rng.choice((0, 1, 2, 2, 3, 3, 4, 7))
  pool = (0, 1, 1, 2, 3, 0.5, 0.1, 0.2, 0.3, -1, 1250, 99.99, 333.33, 1e-9)
  return [rng.choice((*pool, round(rng.uniform(0, 10_000), 2))) for _ in range(n)]


def main() -> None:
  rng = random.Random(SEED)
  record("openingBalanceLines", [_opening_case(rng) for _ in range(500)], "api01_opening_balance_lines.expected.json.gz", ORACLE)
  totals = (0, 1, -1, 2, 3, 7, 10, 100, -100, 101, 12_345, -12_345, 99_999, 5_000_000)
  ore_cases: list[list[object]] = [[t, w] for t in totals for w in ([], [0], [0, 0, 0], [1, 1], [1, 1, 1], [1, 2], [-1, 1], [0.1, 0.2, 0.3])]
  ore_cases += [[rng.choice((*totals, rng.randint(-1_000_000, 1_000_000))), _weights(rng)] for _ in range(500)]
  record("distributeOre", ore_cases, "api01_distribute_ore.expected.json.gz", CUTOFF)
  treatments = ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "reverse_charge_domestic", "export", "exempt", "outside_scope", "unknown")
  forms = ("aktiebolag", "enskild_firma", "ideell_forening", "ekonomisk_forening", "handelsbolag")
  # f55bc8614 takes `{ goods }` in place of the goods delivery country (bookkeeping.delta.20).
  revenue = [[t, f, o] for t, f, o in itertools.product(treatments, forms, ({"goods": True}, {"goods": False}, {}))]
  revenue += [[t, f] for t, f in itertools.product(treatments, forms)]
  revenue += [[t] for t in treatments]
  record("getRevenueAccount", revenue, "api01_get_revenue_account.expected.json.gz", ACCOUNTS)


if __name__ == "__main__":
  main()
