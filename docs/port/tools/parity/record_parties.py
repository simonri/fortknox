"""Re-record the parties.api.01 parity fixtures from Accounted (PLAN §6.2): the identifier display formats every
customer read and export answers, and the supplier stats' roundOre totals.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_parties.py               # writes the *.expected.json.gz files

| Fixture (under parties/)                         | TS                                                                      | Python                                              |
| ------------------------------------------------ | ----------------------------------------------------------------------- | --------------------------------------------------- |
| mask_customer_personal_number.expected.json.gz   | src/lib/customers/mask-personal-number.ts#maskCustomerPersonalNumber    | api.customers.mask_personal_number.mask_customer_personal_number |
| customer_list_identifier.expected.json.gz        | src/lib/customers/mask-personal-number.ts#customerListIdentifier        | api.customers.mask_personal_number.customer_list_identifier      |
| looks_like_swedish_personal_number.expected.json.gz | src/lib/invariants/personal-number-shape.ts#looksLikeSwedishPersonalNumber | api.customers.personal_number_shape.looks_like_swedish_personal_number |
| supplier_stats.expected.json.gz                  | parity:parties_oracle.ts#supplierStats (the route's inline stats block) | api.suppliers.endpoints.supplier_stats              |

The supplier amounts have two decimals, the scale the invoice columns hold: a Decimal sum rounded with roundOre equals
the double sum rounded with roundOre there, which is what the fixture pins (half-öre-adjacent sums, long runs whose
double sum drifts, credit notes).

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PARTIES = HERE.parents[3] / "services/api/src/api/tests/parity/parties"
SEED = 20261117
UNDEFINED = {"$undefined": True}


def digits(rng: random.Random, n: int) -> str:
  return "".join(rng.choice("0123456789") for _ in range(n))


def identifier_corpus(rng: random.Random, n: int) -> list[object]:
  out: list[object] = [
    None,
    UNDEFINED,
    "",
    " ",
    "********-1234",
    "********-????",
    "********-12345",
    "*******-1234",
    "********1234",
    "19900101-1234",
    "199001011234",
    "900101-1234",
    "900101+1234",
    "9001011234",
    "5560125790",
    "556012-5790",
    "16 556012-5790",
    "123",
    "1234",
    "12-34",
    "abc",
    "ab1234",
    "x1y2z3w4",
    "１２３４５６７８９０",
    "19900101 1234",
    "19900101--1234",
    "aaaa" * 20,
    "0" * 76,
    "f" * 80,
  ]
  while len(out) < n:
    pick = rng.random()
    if pick < 0.2:
      out.append(f"{rng.choice(['19', '20'])}{digits(rng, 6)}{rng.choice(['-', '+', ''])}{digits(rng, 4)}")
    elif pick < 0.4:
      out.append(f"{digits(rng, 6)}{rng.choice(['-', '+', '', ' '])}{digits(rng, 4)}")
    elif pick < 0.55:
      out.append(digits(rng, rng.randint(0, 14)))
    elif pick < 0.7:
      out.append("".join(rng.choice("0123456789-+ *?abcXYZ") for _ in range(rng.randint(0, 16))))
    elif pick < 0.85:
      out.append(f"{digits(rng, 2)}{rng.randint(1, 12):02d}{rng.randint(1, 31):02d}-{digits(rng, 4)}")
    else:
      out.append(f"{digits(rng, 2)}{rng.randint(20, 99):02d}{digits(rng, 2)}-{digits(rng, 4)}")
  return out


def row_cases(rng: random.Random, corpus: list[object], n: int) -> list[list[object]]:
  types: list[object] = ["individual", "swedish_business", "eu_business", "non_eu_business", None, UNDEFINED, "", "other"]
  out: list[list[object]] = []
  for t in types:
    for v in corpus[:30]:
      out.append([{"customer_type": t, "org_number": v, "personal_number": None}])
      out.append([{"customer_type": t, "org_number": None, "personal_number": v}])
  while len(out) < n:
    row: dict[str, object] = {}
    for key in ("customer_type", "org_number", "personal_number"):
      if rng.random() < 0.9:
        row[key] = rng.choice(types) if key == "customer_type" else rng.choice(corpus)
    out.append([row])
  return out


def amount(rng: random.Random) -> object:
  pick = rng.random()
  if pick < 0.08:
    return None
  if pick < 0.14:
    return 0
  if pick < 0.5:
    return rng.randint(0, 10**8) / 100
  if pick < 0.7:
    return rng.choice([0.1, 0.2, 0.3, 0.7, 1.1, 2.67, 1.01, 0.01, 0.05, 19.99, 0.07, 1234.56, 99.99])
  if pick < 0.85:
    return -rng.randint(0, 10**6) / 100
  return float(rng.randint(0, 100_000))


def invoice(rng: random.Random) -> dict[str, object]:
  return {
    "status": rng.choice(["registered", "approved", "paid", "credited", "overdue", "partially_paid", "reversed", "disputed"]),
    "total": rng.randint(0, 10**7) / 100,
    "remaining_amount": amount(rng),
    "paid_amount": amount(rng),
    "currency": rng.choice(["SEK", "SEK", "SEK", "EUR", "USD", None, "", "NOK"]),
  }


def stats_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = [[[]]]
  # Long runs of a tenth: the double sum drifts (0.1 + 0.2 = 0.30000000000000004) without leaving the öre.
  for k in (3, 10, 33, 100, 1000):
    out.append([[{"status": "registered", "total": 0.1, "remaining_amount": 0.1, "paid_amount": 0.2, "currency": "SEK"} for _ in range(k)]])
  out.append([[{"status": "registered", "total": 1, "remaining_amount": 1.01, "paid_amount": 2.67, "currency": "SEK"}]])
  while len(out) < n:
    out.append([[invoice(rng) for _ in range(rng.randint(1, 40))]])
  return out


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True, env=dict(os.environ))


def main() -> None:
  rng = random.Random(SEED)
  PARTIES.mkdir(exist_ok=True)
  corpus = identifier_corpus(rng, 4_000)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    mask = "src/lib/customers/mask-personal-number.ts"
    record(mask, "maskCustomerPersonalNumber", [[v] for v in corpus], PARTIES / "mask_customer_personal_number.expected.json.gz", t)
    record(mask, "customerListIdentifier", row_cases(rng, corpus, 6_000), PARTIES / "customer_list_identifier.expected.json.gz", t)
    shape_corpus = [v for v in corpus if isinstance(v, str)]
    record(
      "src/lib/invariants/personal-number-shape.ts",
      "looksLikeSwedishPersonalNumber",
      [[v] for v in shape_corpus],
      PARTIES / "looks_like_swedish_personal_number.expected.json.gz",
      t,
    )
    record("parity:parties_oracle.ts", "supplierStats", stats_cases(rng, 600), PARTIES / "supplier_stats.expected.json.gz", t)


if __name__ == "__main__":
  main()
