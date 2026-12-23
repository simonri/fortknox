"""Re-record bookkeeping.api.10's parity fixtures (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api10.py      # writes the *.expected.json.gz files

Covers buildCutoffNote of lib/core/bookkeeping/kontantmetod-cutoff.ts (empty, blank and whitespace references, under and
over the 50-reference cap). `collection` seeds the legacy half of a cut-off collection (receivables on every treatment,
payables with and without omvänd betalningsskyldighet, credit notes, awkward öre amounts, the three disclosure lists),
in the key order collectKontantmetodCutoff builds them, for the fingerprint record_bookkeeping_delta27.py records.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

CUTOFF = "src/lib/core/bookkeeping/kontantmetod-cutoff.ts"

RATES = {"standard_25": 0.25, "reduced_12": 0.12, "reduced_6": 0.06, "export": 0, "exempt": 0, "reverse_charge": 0}
KINDS = ("eu_goods", "eu_services", "non_eu_services", "domestic_services")
EXPENSE_ACCOUNTS = ("5410", "4010", "6110", "5010", "4535", "6212")


def _amount(rng: random.Random) -> float:
  return round(rng.choice((rng.uniform(1, 500), rng.uniform(500, 50000), rng.choice((100, 1250, 0.01, 99.99, 333.33)))), 2)


def _receivable(rng: random.Random, n: int) -> dict[str, object]:
  treatment = rng.choice(list(RATES))
  sign = -1 if rng.random() < 0.15 else 1
  net = _amount(rng)
  vat = round(net * RATES[treatment], 2)
  return {
    "id": f"inv-{rng.randrange(10**6):06d}-{n}",
    "reference": rng.choice((f"F-{n}", f"{1000 + n}", "", "Faktura ö")),
    "vatTreatment": treatment,
    "goodsDeliveryCountry": rng.choice((None, None, "SE", "DE")) if treatment in ("export", "reverse_charge") else None,
    "outstanding": round((net + vat) * sign, 2),
    "vat": round(vat * sign, 2),
  }


def _payable(rng: random.Random, n: int) -> dict[str, object]:
  sign = -1 if rng.random() < 0.15 else 1
  accounts = rng.sample(EXPENSE_ACCOUNTS, rng.choice((1, 1, 2, 3)))
  amounts = [_amount(rng) for _ in accounts]
  net = round(sum(amounts), 2)
  reverse_charge = rng.random() < 0.3
  vat = 0 if reverse_charge else round(net * rng.choice((0.25, 0.12, 0.06, 0)), 2)
  row: dict[str, object] = {
    "id": f"si-{rng.randrange(10**6):06d}-{n}",
    "reference": rng.choice((f"L-{n}", "", f"LF{n}")),
    "outstanding": round((net + vat) * sign, 2),
    "vat": round(vat * sign, 2),
    "reverseCharge": reverse_charge,
  }
  if reverse_charge:
    rate = rng.choice((25, 12, 6))
    base = round(net * sign, 2)
    row["reverseChargeGroups"] = [{"rate": rate, "base": base, "nonBasisBase": rng.choice((0, base)), "kind": rng.choice(KINDS)}]
  row["netByAccount"] = [{"account": a, "amount": amt} for a, amt in zip(accounts, amounts, strict=True)]
  return row


def collection(rng: random.Random) -> dict[str, object]:
  return {
    "receivables": [_receivable(rng, n) for n in range(rng.choice((0, 1, 2, 5)))],
    "payables": [_payable(rng, n) for n in range(rng.choice((0, 1, 2, 4)))],
    "unknownVatTreatment": rng.sample(["F-9", "F-8", "L-3"], rng.choice((0, 0, 1, 2))),
    "strayVatOnZeroRate": rng.sample(["F-7", "F-6"], rng.choice((0, 0, 1))),
    "undatedSettlements": rng.sample(["F-5", "F-4", "L-2"], rng.choice((0, 0, 1, 3))),
  }


def main() -> None:
  notes = [
    ["Kundfordringar", ["F-1", "F-2"]],
    ["Kundfordringar", [f"F-{i + 1}" for i in range(60)]],
    ["Kundfordringar", [f"F-{i + 1}" for i in range(50)]],
    ["Kundfordringar", [f"F-{i + 1}" for i in range(51)]],
    ["Skulder", ["", "  "]],
    ["Skulder", []],
    ["Vändning leverantörsskulder", ["L-1", " ", "﻿", "L-2", " L-3 "]],
  ]
  record("buildCutoffNote", notes, "api10_build_cutoff_note.expected.json.gz", CUTOFF)


if __name__ == "__main__":
  main()
