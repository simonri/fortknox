"""Re-record the purchasing.api.07 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api07.py         # writes the *.expected.json.gz files

lib/bankgiro/domestic-account.ts: normalizeBankNumber, isValidClearing, isPayableAccountFor and
resolveDomesticBankAccount over seeded clearing/account pairs: 3 to 6 digit clearings, accounts of 0 to 13 digits, the
11-digit form that repeats the clearing, and noise (hyphens, JS and non-JS whitespace, letters, non-ASCII digits).

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
MODULE = "src/lib/bankgiro/domestic-account.ts"
SEED = 20261224

_NOISE = ["-", " ", "\t", "\n", "\u00a0", "\ufeff", "\u2009", "\u0085", "\u001f", "a", "\u0663", "\uff11", "."]


def _digits(rng: random.Random, length: int) -> str:
  return "".join(rng.choice("0123456789") for _ in range(length))


def _noisy(rng: random.Random, value: str) -> str:
  chars = list(value)
  for _ in range(rng.choice([0, 0, 0, 1, 2])):
    chars.insert(rng.randint(0, len(chars)), rng.choice(_NOISE))
  return "".join(chars)


def pairs(rng: random.Random) -> list[list[str | None]]:
  out: list[list[str | None]] = [
    [None, None],
    ["", ""],
    ["8327-9", "1234 5678"],
    ["3300", "33001234567"],
    ["3300", "33011234567"],
    ["83279", "83271234567"],
    ["9420", "4172385\n"],
    ["9420\n", "4172385"],
    ["6000", None],
    [None, "1234567"],
  ]
  for _ in range(3000):
    clearing = rng.choice(["8", "", "", ""]) + _digits(rng, rng.choice([3, 4, 4, 4, 5]))
    account = _digits(rng, rng.randint(0, 13))
    if rng.random() < 0.2:
      account = clearing[:4] + _digits(rng, 7)
    out.append([_noisy(rng, clearing), _noisy(rng, account)])
  return out


def record(export: str, cases: list[list[str | None]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  subprocess.run(["node", str(RUN), MODULE, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  corpus = pairs(random.Random(SEED))
  record("normalizeBankNumber", [[value] for pair in corpus for value in pair], "normalize_bank_number")
  record("isValidClearing", [[pair[0] or ""] for pair in corpus], "is_valid_clearing")
  record("isPayableAccountFor", [[pair[0] or "", pair[1] or ""] for pair in corpus], "is_payable_account_for")
  record("resolveDomesticBankAccount", corpus, "resolve_domestic_bank_account")


if __name__ == "__main__":
  main()
