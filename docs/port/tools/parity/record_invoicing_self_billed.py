"""Re-record the self-billed sale parity fixture from Accounted (PLAN §6.2), invoicing.api.02.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_self_billed.py   # writes self_billed_sale_draft.expected.json.gz

| Fixture (under invoicing/)              | TS                                                              | Python                                                       |
| --------------------------------------- | --------------------------------------------------------------- | ------------------------------------------------------------ |
| self_billed_sale_draft.expected.json.gz | invoicing_self_billed_oracle.ts#resolveDraft (resolveSelfBilledSaleDraft) | api.invoices.self_billed_sale.resolve_self_billed_sale_draft |

The grid crosses every customer type (domestic, EU with and without a validated VAT number, export), quantities and
unit prices that leave sub-öre line totals, every permitted rate plus refused ones, absent per-line rates (the
customer's default), mixed-rate drafts, negative lines, a stated VAT per rate that fits or does not, SEK and foreign currencies with awkward rates, and a missing rate and customer.
The inputs are seeded, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261122

CUSTOMERS = [
  {"id": "c-se-private", "name": "Anna", "customer_type": "individual", "vat_number_validated": None, "country": "SE"},
  {"id": "c-se-business", "name": "AB", "customer_type": "swedish_business", "vat_number_validated": False, "country": "SE"},
  {"id": "c-eu-valid", "name": "GmbH", "customer_type": "eu_business", "vat_number_validated": True, "country": "DE"},
  {"id": "c-eu-unvalidated", "name": "SARL", "customer_type": "eu_business", "vat_number_validated": False, "country": "FR"},
  {"id": "c-eu-null", "name": "BV", "customer_type": "eu_business", "vat_number_validated": None, "country": "NL"},
  {"id": "c-export", "name": "Inc", "customer_type": "non_eu_business", "vat_number_validated": None, "country": "US"},
  {"id": "c-export-no", "name": "AS", "customer_type": "non_eu_business", "vat_number_validated": None, "country": "NO"},
]
QUANTITIES = [1, 2, 3, 0.5, 2.5, 0.333, 1.25, 7.125, 10, 100, 0.01, 12]
PRICES = [99.99, 1234.565, 0.01, 0.05, 33.33, 1.005, 2.675, 12500, 450, 0.1, 19.99, 999.995]
RATES = [25, 12, 6, 0, 7, 25.5]
CURRENCIES = [("SEK", None), ("EUR", 11.4567), ("USD", 10.9876), ("NOK", 0.95432), ("EUR", 11.1111), ("GBP", 13.50125)]


def item(rng: random.Random) -> dict[str, object]:
  line: dict[str, object] = {
    "description": rng.choice(["Konsulttimmar", "Material", "Resa"]),
    "quantity": rng.choice(QUANTITIES) if rng.random() < 0.7 else rng.randint(1, 50_000) / 1000,
    "unit": rng.choice(["st", "tim"]),
    "unit_price": rng.choice(PRICES) if rng.random() < 0.7 else rng.randint(1, 10**7) / 100,
  }
  if rng.random() < 0.75:
    line["vat_rate"] = rng.choice(RATES[:4]) if rng.random() < 0.93 else rng.choice(RATES[4:])
  return line


def stated_vat(rng: random.Random, lines: list[dict[str, object]]) -> list[dict[str, object]]:
  """A document's VAT per rate: the VAT on the summed base give or take a few öre, now and then a rate too many, too few,
  twice, or off by kronor."""
  bases: dict[object, float] = {}
  for line in lines:
    rate = line.get("vat_rate", 25)
    bases[rate] = bases.get(rate, 0.0) + line["quantity"] * line["unit_price"]  # type: ignore[operator]
  jitter = [0, 0, 0, 0.01, -0.01, 0.02, -0.02, 5]
  stated = [{"vat_rate": rate, "vat_amount": round(base * rate / 100 + rng.choice(jitter), 2) + 0.0} for rate, base in bases.items()]  # type: ignore[operator]
  odd = rng.random()
  if odd < 0.05:
    stated.append(dict(stated[0]))
  elif odd < 0.1:
    stated.pop()
  elif odd < 0.15:
    stated.append({"vat_rate": 12, "vat_amount": 1})
  return stated


def cases(rng: random.Random, n: int) -> list[list[object]]:
  out: list[list[object]] = []
  for _ in range(n):
    customer = rng.choice(CUSTOMERS)
    currency, rate = rng.choice(CURRENCIES)
    lines = [item(rng) for _ in range(rng.choice([1, 1, 2, 3, 4]))]
    if len(lines) > 1 and rng.random() < 0.3:
      lines[-1]["unit_price"] = -lines[-1]["unit_price"]  # type: ignore[operator]
    stated = {"vat_breakdown": stated_vat(rng, lines)} if rng.random() < 0.4 else {}
    rate_row = None if rate is None or rng.random() < 0.04 else {"rate": rate, "date": "2026-07-01"}
    out.append(
      [
        customer if rng.random() > 0.02 else None,
        rate_row,
        {
          "customer_id": customer["id"],
          "external_invoice_number": "SB-1",
          "invoice_date": "2026-07-02",
          "due_date": "2026-08-01",
          "currency": currency,
          "items": lines,
          **stated,
        },
      ]
    )
  return out


def main() -> None:
  rng = random.Random(SEED)
  OUT.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "self_billed.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases(rng, 3000)]}))
    out = OUT / "self_billed_sale_draft.expected.json.gz"
    subprocess.run(["node", str(RUN), "parity:invoicing_self_billed_oracle.ts", "resolveDraft", str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


if __name__ == "__main__":
  main()
