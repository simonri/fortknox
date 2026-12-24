"""Re-record the build-invoice-write parity fixture from Accounted (PLAN §6.2), invoicing.api.04.

  docs/port/tools/parity/setup.sh                                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_build_invoice_write.py   # writes build_invoice_write.expected.json.gz

| Fixture (under invoicing/)            | TS                                                                         | Python                                                  |
| ------------------------------------- | -------------------------------------------------------------------------- | ------------------------------------------------------- |
| build_invoice_write.expected.json.gz  | invoicing_build_invoice_write_oracle.ts#build (buildInvoiceWriteData)      | api.invoices.build_invoice_write.build_invoice_write_data |

The grid crosses every document type (invoice, proforma, delivery_note, quote), every customer type and VAT-number
state, momsregistrerad or not, accrual and cash method, per-invoice VAT overrides with and without a delivery country,
SEK and foreign currencies with awkward rates (and a missing rate), quantities, prices and discounts that leave
sub-öre line totals, mixed and refused rates, text rows, posting-account and article overrides (valid and not),
periodisering lines, ROT / RUT / grön teknik lines with every personnummer source (typed, kept from the draft, the
customer card, none) and both housing shapes, and the free-text header fields. The inputs are seeded, so a re-record
against the same Accounted commit reproduces the file byte for byte.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261123

PERSONAL_NUMBERS = [None, None, "121212-1212", "191212121212", "811218-9876", "12345", ""]
CUSTOMERS = [
  ("individual", None, None, "SE"),
  ("individual", None, None, None),
  ("swedish_business", "SE556677889901", False, "SE"),
  ("eu_business", "DE123456789", True, "DE"),
  ("eu_business", "FR12345678901", False, "FR"),
  ("eu_business", "NL123456789B01", None, "NL"),
  ("eu_business", "SE556677889901", True, "SE"),
  ("eu_business", "DE123456789", True, None),
  ("non_eu_business", None, None, "US"),
  ("non_eu_business", None, None, "NO"),
]
QUANTITIES = [1, 2, 3, 0.5, 2.5, 0.333, 1.25, 7.125, 10, 100, 0.01, 12, 0.1, 0.7]
PRICES = [99.99, 1234.565, 0.01, 0.05, 33.33, 1.005, 2.675, 12500, 450, 0.1, 19.99, 999.995, 0.2, 0.3]
DISCOUNTS = [None, 0, 10, 12.5, 33.333, 50, 100, 7.5]
RATES = [25, 12, 6, 0]
BAD_RATES = [7, 25.5]
CURRENCIES = [("SEK", None), ("EUR", 11.4567), ("USD", 10.9876), ("NOK", 0.95432), ("EUR", 11.1111), ("GBP", 13.50125), ("DKK", 1.53678)]
VALID_ACCOUNTS = ["3001", "3041", "2420", "1510", "3740"]
ACCOUNTS = [*VALID_ACCOUNTS, "3999", "2999"]
VALID_ARTICLES = ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"]
ARTICLES = [*VALID_ARTICLES, "00000000-0000-4000-8000-0000000000ff"]
WORK_TYPES = {
  "rot": ["BYGG", "EL", "VVS", "MALNING", " BYGG ", "STAD", None],
  "rut": ["STAD", "TRADGARD", "IT", "FLYTT", "BYGG", None],
  "gron_teknik": ["INSTALLATION_SOLCELLER", "INSTALLATION_LAGRING", "INSTALLATION_LADDPUNKT", "EL", None],
}


def customer(rng: random.Random, i: int) -> dict[str, object]:
  ctype, vat_number, validated, country = rng.choice(CUSTOMERS)
  return {
    "id": f"cust-{i}",
    "customer_type": ctype,
    "vat_number": vat_number,
    "vat_number_validated": validated,
    "personal_number": rng.choice(PERSONAL_NUMBERS) if ctype == "individual" or rng.random() < 0.1 else None,
    "country": country,
  }


def amount(rng: random.Random, choices: list[float], spread: int) -> float:
  return rng.choice(choices) if rng.random() < 0.7 else rng.randint(1, spread) / 1000


def item(rng: random.Random, deductions: bool, accruals: bool) -> dict[str, object]:
  if rng.random() < 0.08:
    line: dict[str, object] = {"line_type": "text", "description": rng.choice(["Rubrik", "", "Notering"]), "quantity": 0, "unit": "", "unit_price": 0}
    return line
  line = {
    "description": rng.choice(["Konsulttimmar", "Material", "Resa", "Arbete"]),
    "quantity": amount(rng, QUANTITIES, 50_000),
    "unit": rng.choice(["st", "tim"]),
    "unit_price": amount(rng, PRICES, 10**8),
  }
  if rng.random() < 0.3:
    line["line_type"] = "product"
  discount = rng.choice(DISCOUNTS)
  if discount is not None or rng.random() < 0.5:
    line["discount_percent"] = discount
  if rng.random() < 0.75:
    line["vat_rate"] = rng.choice(RATES) if rng.random() < 0.94 else rng.choice(BAD_RATES)
  if rng.random() < 0.15:
    line["revenue_account"] = rng.choice(ACCOUNTS)
  elif rng.random() < 0.05:
    line["revenue_account"] = None
  if rng.random() < 0.12:
    line["article_id"] = rng.choice(ARTICLES)
  if rng.random() < 0.05:
    line["sales_order_item_id"] = "soi-1"
  if rng.random() < 0.1:
    line["dimensions"] = {"1": "100", "6": "P1"}
  if deductions and rng.random() < 0.6:
    kind = rng.choice(["rot", "rut", "gron_teknik"])
    line["deduction_type"] = kind
    line["labor_hours"] = rng.choice([None, 1, 2.5, 8, 0.25, 40])
    line["work_type"] = rng.choice(WORK_TYPES[kind])
    if rng.random() < 0.2:
      line["housing_designation"] = rng.choice(["Uppsala Kåbo 1:1", "", None])
    if rng.random() < 0.1:
      line["apartment_number"] = "1102"
      line["brf_org_number"] = "7696001234"
  if accruals and rng.random() < 0.5:
    line["accrual_period_start"] = "2026-07-01"
    line["accrual_period_end"] = rng.choice(["2026-12-31", "2027-06-30"])
    if rng.random() < 0.4:
      line["accrual_balance_account"] = rng.choice(["2970", "2990", None])
  return line


def case(rng: random.Random, i: int) -> list[object]:
  document_type = rng.choices(["invoice", "proforma", "delivery_note", "quote"], weights=[6, 1, 1.5, 1.5])[0]
  deductions = rng.random() < 0.25
  accruals = rng.random() < 0.12
  cust = customer(rng, i)
  currency, rate = rng.choice(CURRENCIES)
  settings_roll = rng.random()
  settings = (
    None
    if settings_roll < 0.05
    else {"vat_registered": settings_roll > 0.12 if settings_roll < 0.97 else None, "accounting_method": rng.choice(["accrual", "accrual", "cash", None])}
  )
  world = {"settings": settings, "accounts": VALID_ACCOUNTS, "articles": VALID_ARTICLES}
  rate_row = None if rate is None or rng.random() < 0.05 else {"rate": rate, "date": "2026-07-01"}

  data: dict[str, object] = {
    "customer_id": cust["id"],
    "invoice_date": "2026-07-02",
    "due_date": "2026-08-01",
    "currency": currency,
    "items": [item(rng, deductions, accruals) for _ in range(rng.choice([1, 1, 2, 3, 4, 6]))],
  }
  optional: list[tuple[str, float, list[object]]] = [
    ("delivery_date", 0.25, ["2026-06-15", "2026-07-02", None, ""]),
    ("valid_until", 0.3 if document_type == "quote" else 0.05, ["2026-09-01", None]),
    ("your_reference", 0.3, ["Anna", ""]),
    ("our_reference", 0.3, ["Bo"]),
    ("invoice_marking", 0.3, ["  PO-123  ", "", "   "]),
    ("notes", 0.2, ["Tack!", ""]),
    ("payment_link_url", 0.2, ["https://pay.example/x ", "", "  "]),
    ("payment_link_auto", 0.3, [True, False]),
    ("ore_rounding", 0.3, [True, False]),
    ("qr_mode", 0.2, ["auto", "bank_app", "swish", "payment_link", "none", None]),
    ("default_dimensions", 0.15, [{"1": "100"}, {}]),
    ("vat_treatment", 0.15, ["standard", "export", "reverse_charge", None]),
    ("delivery_country", 0.15, ["DE", "de", "US", "SE", "NO", None, ""]),
    ("deduction_personnummer", 0.5 if deductions else 0.03, ["19121212-1212", "121212-1212", " 811218-9876 ", "12345", "", "  "]),
    ("deduction_housing_designation", 0.5 if deductions else 0.03, ["Uppsala Kåbo 1:1", "  ", ""]),
    ("deduction_apartment_number", 0.2 if deductions else 0.02, ["1102", " "]),
    ("deduction_brf_org_number", 0.2 if deductions else 0.02, ["7696001234", ""]),
  ]
  for key, p, values in optional:
    if rng.random() < p:
      data[key] = rng.choice(values)

  if deductions and rng.random() < 0.6:
    # A claim that gets past the gates, so the deduction amounts themselves are recorded.
    document_type = "invoice"
    cust.update(customer_type="individual", country="SE", vat_number=None, vat_number_validated=None)
    world["settings"] = {"vat_registered": True, "accounting_method": "accrual"}
    for key in ("vat_treatment", "delivery_country", "deduction_apartment_number", "deduction_brf_org_number"):
      data.pop(key, None)
    for line in data["items"]:  # type: ignore[union-attr]
      for key in ("revenue_account", "article_id", "apartment_number", "brf_org_number"):
        line.pop(key, None)
      if "vat_rate" in line:
        line["vat_rate"] = rng.choice([25, 25, 12, 6])
      if line.get("deduction_type") and rng.random() < 0.8:
        line["work_type"] = rng.choice([w for w in WORK_TYPES[line["deduction_type"]] if w])
        line["labor_hours"] = rng.choice([1, 2.5, 8, 40])
    pn_source = rng.random()
    if pn_source < 0.5:
      data["deduction_personnummer"] = rng.choice(["19121212-1212", "121212-1212", " 811218-9876 "])
    else:
      data.pop("deduction_personnummer", None)
      if pn_source < 0.75:
        cust["personal_number"] = rng.choice(["121212-1212", "191212121212", "811218-9876"])
    if rng.random() < 0.85:
      data["deduction_housing_designation"] = "Uppsala Kåbo 1:1"
  params: dict[str, object] = {"customer": cust, "documentType": document_type, "input": data}
  if rng.random() < 0.25:
    params["existingPersonnummer"] = rng.choice([{"encrypted": "stored-ciphertext", "last4": "1212"}, {"encrypted": "stored-ciphertext", "last4": None}, None])
  if rng.random() < 0.15:
    params["existingVatOverride"] = rng.choice(
      [{"vat_treatment": "export", "delivery_country": "US"}, {"vat_treatment": "standard", "delivery_country": None}, {"vat_treatment": None, "delivery_country": "DE"}, None]
    )
  return [world, rate_row, params]


def main() -> None:
  rng = random.Random(SEED)
  OUT.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "build_invoice_write.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": case(rng, i)} for i in range(4000)]}))
    out = OUT / "build_invoice_write.expected.json.gz"
    # personnummer.ts seals with its dev key only against a local Supabase.
    env = {**os.environ, "NEXT_PUBLIC_SUPABASE_URL": "http://localhost:54321"}
    subprocess.run(["node", str(RUN), "parity:invoicing_build_invoice_write_oracle.ts", "build", str(inputs), "--out", str(out)], check=True, env=env)


if __name__ == "__main__":
  main()
