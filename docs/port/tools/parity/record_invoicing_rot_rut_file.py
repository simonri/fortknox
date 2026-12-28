"""Re-record the ROT/RUT begäran parity fixtures from Accounted (PLAN §6.2), invoicing.api.02.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_rot_rut_file.py  # writes the four fixtures below

| Fixture (under invoicing/)                | TS                                                         | Python                                             |
| ----------------------------------------- | ---------------------------------------------------------- | -------------------------------------------------- |
| rot_rut_file.expected.json.gz             | src/lib/invoices/rot-rut-file.ts#buildRotRutFile           | api.invoices.rot_rut_file.build_rot_rut_file       |
| gron_teknik_claim.expected.json.gz        | src/lib/invoices/gron-teknik-claim.ts#evaluateGronTeknikClaim | api.invoices.gron_teknik_claim.evaluate_gron_teknik_claim |
| gron_teknik_file.expected.json.gz         | src/lib/invoices/gron-teknik-file.ts#buildGronTeknikFile   | api.invoices.gron_teknik_file.build_gron_teknik_file |
| invoice_customer_outstanding.expected.json.gz | src/lib/bookkeeping/customer-share.ts#invoiceCustomerOutstanding | api.invoices.customer_share.invoice_customer_outstanding |

The invoices are seeded: ROT, RUT and grön teknik lines (and mixes), text rows, öre deductions (62,50, 187,50,
3 000,40), fractional and out-of-range hours, schablon services, unknown work types, fastighet / lägenhet + BRF
orgnr (10, 12, invalid digits, over-long), paid / partially paid / unpaid with and without the customer share
settled, reclaimed deductions, missing and future payment dates, payment years either side of the 31 January
deadline, SEK and foreign currencies with and without a booking rate, invoice numbers longer than 20 characters or
with XML specials. The buyer's personnummer is plaintext 12 digits (decryptPersonnummer returns those as they are)
or a value that does not decrypt, so no key is involved. Files of 300 invoices paid in one year hit the 100-ärende cap.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261123

ROT_CODES = ["BYGG", "EL", "GLAS_PLAT", "MARK_DRAN", "MURNING", "MALNING", "VVS"]
RUT_CODES = ["STAD", "KLAD", "SNOSKOTTNING", "TRADGARD", "BARNPASS", "PERSONLIG_OMS", "FLYTT", "IT", "REPARATION", "MOBLERING", "TILLSYN", "TRANSPORT", "TVATT"]
GRON_CODES = ["INSTALLATION_SOLCELLER", "INSTALLATION_LAGRING", "INSTALLATION_LADDPUNKT", " INSTALLATION_LAGRING "]
BAD_CODES = ["", None, "SNICKERI", "bygg"]
AMOUNTS = [10000, 625, 125.5, 0.01, 3.2, 33333.49, 16000, 1000.4, 499.99, 1.6]
DEDUCTIONS = [3000, 62.5, 187.5, 3000.4, 0.4, 0, 7500, 10000, 1.99, 0.99]
HOURS = [25, 2.5, 0.4, 0, None, 1000, 999.4, 1, 0.5, 12]
PROPERTIES = [
  {"housing_designation": "Stockholm Vasastan 1:23"},
  {"housing_designation": "  Exempelby 1:1  "},
  {"housing_designation": "X" * 41},
  {"apartment_number": "1102", "brf_org_number": "769600-1234"},
  {"apartment_number": "1102", "brf_org_number": "167696001234"},
  {"apartment_number": "1102", "brf_org_number": "557696001234"},
  {"apartment_number": "1102", "brf_org_number": "12-34"},
  {"apartment_number": "A" * 26, "brf_org_number": "7696001234"},
  {"apartment_number": "1102"},
  {"housing_designation": "   "},
  {},
]
PAID_AT = ["2026-06-20T10:00:00+00:00", "2025-12-30T10:00:00+00:00", "2025-01-15T00:00:00+00:00", "2027-02-01T08:00:00+00:00", None, "2024-11-11"]
TODAYS = ["2026-07-02", "2026-01-31", "2026-02-01", "2027-01-31"]
CURRENCIES = [("SEK", None), (None, None), ("EUR", 11.4567), ("EUR", None), ("USD", 0), ("NOK", 0.95432)]
PNRS = ["198406012388", "194107081230", "19840601238", "not-a-ciphertext", None, ""]
NUMBERS = ["F-1001", None, "F-<&>\"'-1", "F-" + "9" * 25, "96458"]


def line(rng: random.Random, kind: str | None, clean: bool) -> dict[str, object]:
  codes = {"rot": ROT_CODES, "rut": RUT_CODES, "gron_teknik": GRON_CODES}.get(kind or "", ROT_CODES)
  work_type = rng.choice(codes) if clean or rng.random() < 0.9 else rng.choice(BAD_CODES)
  if not clean and rng.random() < 0.05:
    work_type = rng.choice(ROT_CODES + RUT_CODES + GRON_CODES)
  total = rng.choice(AMOUNTS) if rng.random() < 0.6 else rng.randint(1, 5_000_000) / 100
  if kind is None and rng.random() < 0.3:
    total = -total  # a rabatt row: övrig kostnad can go negative before the floor
  share = rng.choice([0.3, 0.5, 0.15, 0.5, 0.3]) if clean else rng.choice([0.3, 0.5, 0.15, 0.7])
  out: dict[str, object] = {
    "line_type": "text" if not clean and rng.random() < 0.04 else rng.choice(["product", "service", None]),
    "line_total": total,
    "vat_amount": round(total * rng.choice([0.25, 0.12, 0]), 2),
    "deduction_type": kind,
    "deduction_amount": (rng.choice(DEDUCTIONS) if not clean and rng.random() < 0.7 else round(total * 1.25 * share, 2)) if kind else None,
    "labor_hours": rng.choice([25, 2.5, 1, 12, 0.5, 7.25, 998.6]) if clean else rng.choice(HOURS),
    "work_type": work_type if kind else None,
    **(rng.choice(PROPERTIES[:2] + PROPERTIES[3:5]) if clean else rng.choice(PROPERTIES)),
  }
  return out


def invoice(rng: random.Random, i: int, family: str) -> dict[str, object]:
  """60 % built to pass (so the arithmetic and the XML are exercised), the rest breaking rules at random."""
  clean = rng.random() < 0.6
  kinds = {"rot": ["rot"], "rut": ["rut"], "gron": ["gron_teknik"]}[family]
  if not clean and rng.random() < 0.08:
    kinds = kinds + [rng.choice(["rot", "rut", "gron_teknik"])]
  items = [line(rng, rng.choice(kinds), clean) for _ in range(rng.choice([1, 1, 1, 2, 3]))]
  if rng.random() < 0.3:
    items.append(line(rng, None, clean))
  total = rng.choice([12500, 25000, 20000, 9375.5, 5000.01])
  deduction = rng.choice([3000, 7500, 62.5, 3000.4]) if clean else rng.choice([3000, 7500, 10000, 62.5, 0, None, 3000.4])
  status = rng.choice(["paid", "paid", "paid", "partially_paid"]) if clean else rng.choice(["paid", "paid", "paid", "partially_paid", "sent"])
  paid = rng.choice([total - deduction, total, total - deduction + 0.4]) if clean else rng.choice([total, total - (deduction or 0), 1000, 0, None])
  currency, rate = rng.choice(CURRENCIES) if rng.random() < 0.3 else ("SEK", None)
  return {
    "id": f"00000000-0000-4000-8000-{i:012d}",
    "invoice_number": rng.choice(NUMBERS),
    "status": status,
    "total": total,
    "paid_amount": paid,
    "paid_at": rng.choice(PAID_AT[:3]) if clean else rng.choice(PAID_AT) if rng.random() < 0.95 else None,
    "deduction_total": deduction,
    "deduction_reclaimed_total": 0 if clean else rng.choice([0, 0, 0, 0, None, 500]),
    "deduction_personnummer_encrypted": rng.choice(PNRS) if not clean and rng.random() < 0.2 else rng.choice(PNRS[:2]),
    "currency": currency,
    "exchange_rate": rate,
    "items": items,
  }


def file_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  counter = 0
  for k in range(n):
    type_ = rng.choice(["rot", "rut"])
    size = rng.choice([1, 1, 2, 3, 5]) if k % 50 else 104 if k % 100 else 300
    invoices = []
    for _ in range(size):
      counter += 1
      invoices.append(invoice(rng, counter, type_ if rng.random() < 0.85 else rng.choice(["rot", "rut", "gron"])))
    if k % 100 == 0:
      # One payment year, so more than 100 pass and the cap blocks the rest.
      for inv in invoices:
        inv["paid_at"] = PAID_AT[0]
    name = rng.choice(["ROT 2026-07-02", "Begäran <&> med långt namn", "R", "RUT juli"])
    today = rng.choice(TODAYS)
    out.append([{"type": type_, "name": name, "invoices": invoices, "today": today if k % 100 else "2026-07-02"}])
  return out


def gron_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for i in range(n):
    inv = invoice(rng, i, "gron" if rng.random() < 0.85 else rng.choice(["rot", "rut"]))
    if rng.random() < 0.5:
      inv["deduction_total"] = rng.choice([10000, 60000, 7500])
    out.append([inv, {"today": rng.choice(TODAYS)} if rng.random() < 0.9 else {}])
  return out


def gron_file_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  counter = 0
  for k in range(n):
    invoices = []
    for _ in range(rng.choice([1, 1, 2, 3, 5]) if k % 60 else 220):
      counter += 1
      invoices.append(invoice(rng, counter, "gron" if rng.random() < 0.9 else rng.choice(["rot", "rut"])))
    if k % 60 == 0:
      for inv in invoices:
        inv["paid_at"] = PAID_AT[0]
    name = rng.choice(["GT 2026-07-02", "Begäran <&> med långt namn", "G"])
    out.append([{"name": name, "utforare": "165566778899", "invoices": invoices, "today": rng.choice(TODAYS) if k % 60 else "2026-07-02"}])
  return out


def share_cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for _ in range(n):
    total = rng.choice([12500, -12500, 0, 9375.55, -0.01, 1.005]) if rng.random() < 0.5 else rng.randint(-10**7, 10**7) / 100
    deduction = rng.choice([None, 0, 3000, 62.5, -3000, 7500.335]) if rng.random() < 0.6 else rng.randint(0, 10**6) / 100
    reclaimed = rng.choice([None, 0, 500, 99999, -200])
    paid = rng.choice([0, 9500, 12500, 0.3]) if rng.random() < 0.5 else rng.randint(0, 10**7) / 100
    out.append([{"total": total, "deduction_total": deduction, "deduction_reclaimed_total": reclaimed}, paid])
  return out


def record(module: str, export: str, cases: list[list[object]], out_name: str) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{out_name}.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(OUT / f"{out_name}.expected.json.gz")], check=True)


def main() -> None:
  rng = random.Random(SEED)
  OUT.mkdir(exist_ok=True)
  record("src/lib/invoices/rot-rut-file.ts", "buildRotRutFile", file_cases(rng, 1500), "rot_rut_file")
  record("src/lib/invoices/gron-teknik-claim.ts", "evaluateGronTeknikClaim", gron_cases(rng, 1500), "gron_teknik_claim")
  record("src/lib/invoices/gron-teknik-file.ts", "buildGronTeknikFile", gron_file_cases(random.Random(SEED + 1), 600), "gron_teknik_file")
  record("src/lib/bookkeeping/customer-share.ts", "invoiceCustomerOutstanding", share_cases(rng, 3000), "invoice_customer_outstanding")


if __name__ == "__main__":
  main()
