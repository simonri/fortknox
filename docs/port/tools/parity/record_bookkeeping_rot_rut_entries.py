"""Re-record bookkeeping.api.06's parity fixtures for the early-ported rot/rut payout and reclaim verifikat (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_rot_rut_entries.py    # writes the rot_rut_*.expected.json.gz files

Covers, through bookkeeping_rot_rut_entries_oracle.ts (engine stand-in: the CreateJournalEntryInput is recorded, or
the throw): createRotRutPayoutSetEntry over seeded bundles of one to five begäran (mixed ROT / RUT / grön teknik and
an unknown kind, so every 'ROT/RUT-avdrag' / 'skattereduktion' label and per-leg 1513 text), öresavrundning legs on
3740 below, at and past ORE_ROUNDING_SETTLEMENT_MAX * max(invoiceCount, 1), negative and tie roundings (the
'Invalid öre rounding ...' message's number digits), bank accounts, no open period and an empty bundle;
createRotRutPayoutEntry over single begäran; createRotRutReclaimEntry over seeded per-invoice legs including shares
that round to 0 or below and are dropped, all-dropped sets, and invoiceNumber null (the invoice id in the text);
payout legs with kontantmetoden's `recognition` (whole, partial, above the leg, and lines that do not add up);
createMigratedDeductionEntry over seeded deductions, positive or not. The
inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record

ORACLE = "parity:bookkeeping_rot_rut_entries_oracle.ts"
SEED = 20261120

KINDS = ["rot", "rut", "gron_teknik"]
NAMES = ["Begäran 2026-03", "ROT mars", "Begäran, del 2", "Grön teknik Å/Ä/Ö", "B-17", ""]
DATES = ["2026-03-14", "2026-12-31", "2027-01-01", "2025-06-30"]
INVOICE_IDS = ["0f6c1d2e-aaaa-bbbb-cccc-1234567890ab", "9a8b7c6d-1111-2222-3333-444455556666"]


def _kind(rng: random.Random) -> str:
  return "okand" if rng.random() < 0.03 else rng.choice(KINDS)


def _amount(rng: random.Random) -> float:
  kind = rng.randrange(6)
  if kind == 0:
    return float(rng.randint(1, 75000))
  if kind == 1:
    return rng.randint(1, 5 * 10**6) / 100
  if kind == 2:
    return rng.randint(1, 5 * 10**7) / 1000
  if kind == 3:
    return rng.randint(0, 10**5) + rng.choice((0.005, 0.015, 0.125, 0.995, 0.0049999))
  if kind == 4:
    return rng.randint(1, 10**8) / 10**4
  return rng.choice((0.01, 0.1 + 0.2, 1e-7, 1e9 + 0.5, 0.0))


def _ore_rounding(rng: random.Random, count: object) -> object:
  bound = max(count if isinstance(count, (int, float)) else 1, 1)
  kind = rng.randrange(12) if rng.random() < 0.25 else rng.choice((0, 4, 9, 10))  # mostly valid
  if kind <= 3:
    return rng.randint(0, int(bound * 100) - 1) / 100
  if kind == 4:
    return rng.choice((0, 0.0, None))
  if kind == 5:
    return bound  # at the bound: refused
  if kind == 6:
    return round(bound - rng.choice((0.001, 0.004, 0.005, 0.006, 0.0049)), 4)  # rounds to or under the bound
  if kind == 7:
    return rng.choice((-0.01, -0.004, -0.005, -0.006, -1.5))
  if kind == 8:
    return rng.choice((bound + 0.5, 12345.678, 1e21, 2.675, 0.30000000000000004))
  if kind == 9:
    return rng.randint(0, 10**4) / 10**4
  return "absent"


def _payout_leg(rng: random.Random, index: int) -> dict[str, object]:
  leg: dict[str, object] = {
    "requestId": f"req-{index}-{rng.randrange(10**6)}",
    "requestName": rng.choice(NAMES) + ("" if rng.random() < 0.5 else f" #{index}"),
    "deductionType": _kind(rng),
    "amount": _amount(rng),
  }
  count = rng.choice(("absent", "absent", None, 0, 1, 2, 3, 7, 2.5, 0.5, -2))
  if count != "absent":
    leg["invoiceCount"] = count
  ore = _ore_rounding(rng, count)
  if ore != "absent":
    leg["oreRounding"] = ore
  return leg


def _period(rng: random.Random) -> object:
  return None if rng.random() < 0.05 else rng.choice(("fp-2026", "fp-2027"))


def _bank(rng: random.Random, params: dict[str, object]) -> None:
  bank = rng.choice(("absent", "absent", None, "1930", "1940", "1920", ""))
  if bank != "absent":
    params["bankAccount"] = bank


def _payout_set(rng: random.Random) -> list[object]:
  size = 0 if rng.random() < 0.02 else rng.choice((1, 1, 2, 2, 3, 4, 5))
  params: dict[str, object] = {"paymentDate": rng.choice(DATES), "legs": [_payout_leg(rng, i) for i in range(size)]}
  if size > 1 and rng.random() < 0.3:  # a same-kind bundle
    kind = rng.choice(KINDS)
    for leg in params["legs"]:  # type: ignore[attr-defined]
      leg["deductionType"] = kind
  _bank(rng, params)
  return [_period(rng), params]


def _payout(rng: random.Random) -> list[object]:
  leg = _payout_leg(rng, 0)
  params: dict[str, object] = {"paymentDate": rng.choice(DATES), **leg}
  _bank(rng, params)
  return [_period(rng), params]


def _reclaim_amount(rng: random.Random) -> float:
  if rng.random() < 0.15:
    return rng.choice((0, 0.0, 0.004, 0.0049999, 0.005, -0.004, -0.005, -12.5, 0.006))
  return _amount(rng)


def _reclaim(rng: random.Random) -> list[object]:
  size = 0 if rng.random() < 0.02 else rng.choice((1, 1, 2, 3, 4, 6))
  legs = []
  for i in range(size):
    legs.append(
      {
        "invoiceId": rng.choice(INVOICE_IDS) if rng.random() < 0.5 else f"inv-{i}",
        "invoiceNumber": rng.choice((None, "1001", "F-2026-17", "")),
        "amount": _reclaim_amount(rng),
      }
    )
  if size and rng.random() < 0.05:  # every share rounds away
    for leg in legs:
      leg["amount"] = rng.choice((0, 0.004, -3))
  params = {
    "requestId": f"req-{rng.randrange(10**6)}",
    "requestName": rng.choice(NAMES),
    "deductionType": _kind(rng),
    "bookingDate": rng.choice(DATES),
    "legs": legs,
  }
  return [_period(rng), params]


def _recognition(rng: random.Random) -> list[object]:
  """A payout set whose legs may carry a recognition: revenue and moms lines of a part of the leg."""
  legs = []
  for i in range(rng.choice((1, 1, 2, 3))):
    amount = rng.randint(100, 5 * 10**6) / 100
    leg: dict[str, object] = {"requestId": f"req-{i}", "requestName": f"B-{i}", "deductionType": rng.choice(KINDS), "amount": amount}
    if rng.random() < 0.4:
      leg["oreRounding"] = rng.randint(0, 99) / 100
    if rng.random() < 0.8:
      part = rng.choice((amount, amount, round(amount * rng.random(), 2), round(amount + 1, 2), 0))
      moms = round(part * 0.2, 2)
      lines = [
        {"account_number": "3001", "debit_amount": 0, "credit_amount": round(part - moms, 2), "line_description": "Försäljning"},
        {"account_number": rng.choice(("2611", "2621")), "debit_amount": 0, "credit_amount": moms, "line_description": "Utgående moms"},
      ]
      if rng.random() < 0.2:
        lines.append({"account_number": "3740", "debit_amount": 0.5, "credit_amount": 0, "line_description": "Rabatt"})
        part = round(part - 0.5, 2) if rng.random() < 0.5 else part
      leg["recognition"] = {"amount": part, "lines": lines}
    legs.append(leg)
  return [_period(rng), {"paymentDate": rng.choice(DATES), "bankAccount": rng.choice(("1930", "1940")), "legs": legs}]


def _migrated(rng: random.Random) -> list[object]:
  params = {
    "invoiceId": rng.choice(INVOICE_IDS),
    "invoiceNumber": rng.choice((None, "1001", "F-2026-17", "")),
    "deductionType": _kind(rng),
    "amount": _reclaim_amount(rng),
    "bookingDate": rng.choice(DATES),
  }
  return [_period(rng), params]


def main() -> None:
  rng = random.Random(SEED)
  record("payoutSet", [_payout_set(rng) for _ in range(1500)], "rot_rut_payout_set_entry.expected.json.gz", ORACLE)
  record("payout", [_payout(rng) for _ in range(500)], "rot_rut_payout_entry.expected.json.gz", ORACLE)
  record("reclaim", [_reclaim(rng) for _ in range(800)], "rot_rut_reclaim_entry.expected.json.gz", ORACLE)
  record("payoutSet", [_recognition(rng) for _ in range(500)], "rot_rut_payout_recognition.expected.json.gz", ORACLE)
  record("migratedDeduction", [_migrated(rng) for _ in range(300)], "rot_rut_migrated_deduction.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
