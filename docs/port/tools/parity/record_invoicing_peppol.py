"""Record the Peppol BIS Billing 3 parity fixture from Accounted (PLAN §4.6: Peppol UBL is byte-exact).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_peppol.py      # writes invoicing/peppol_bis_billing.expected.json.gz

| Fixture (under invoicing/)              | TS                                                                        | Python                                                            |
| --------------------------------------- | ------------------------------------------------------------------------- | ----------------------------------------------------------------- |
| peppol_bis_billing.expected.json.gz     | src/lib/invoices/peppol-bis-billing.ts#generatePeppolBisBillingInvoice     | api.invoices.peppol_bis_billing.generate_peppol_bis_billing_invoice |

Each case is one `{invoice, customer, items, company, preview?}` as PostgREST handed it (numbers as JSON numbers). Most cases are
valid documents, so the recorded value is the XML; the rest break one rule each, so the issue list is recorded. Attachments are Buffers, which a JSON fixture cannot hold; the
ported unit tests pin their bytes. The
inputs are seeded, so a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import math
import random
import subprocess
import tempfile
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261122
UNITS = ["st", "tim", "dag", "månad", "km", "kg", "m", "kvm", "år", "l", "m3", "vecka"]
DESCRIPTIONS = [
  "Konsulttimmar",
  "Licens & support <årsvis>",
  'Material "Premium"',
  "Resa Stockholm - Göteborg éü",
  "Rad ett\nRad två\n\n  med indrag",
  "  Utrustning  ",
  "Kaffe 'Brygg'",
  "Tjänst\tmed tabb",
]


def luhn_digit(digits: str) -> int:
  total = 0
  for i, ch in enumerate(reversed(digits)):
    product = int(ch) * (2 if i % 2 == 0 else 1)
    total += product - 9 if product > 9 else product
  return (10 - total % 10) % 10


def org_number(rng: random.Random, third: int | None = None) -> str:
  head = f"{rng.randint(1, 9)}{rng.randint(0, 9)}{third if third is not None else rng.randint(2, 9)}{rng.randint(0, 999999):06d}"
  return head + str(luhn_digit(head))


def bankgiro(rng: random.Random) -> str:
  head = f"{rng.randint(100000, 9999999)}"
  digits = head + str(luhn_digit(head))
  return f"{digits[:-4]}-{digits[-4:]}"


def plusgiro(rng: random.Random) -> str:
  head = f"{rng.randint(1, 9999999)}"
  return f"{head}-{luhn_digit(head)}"


def se_iban(rng: random.Random) -> str:
  bban = f"{rng.randint(0, 10**20 - 1):020d}"
  rearranged = bban + "2814" + "00"  # S=28, E=14
  check = 98 - int(rearranged) % 97
  return f"SE{check:02d}{bban}"


def ore(x: float) -> float:
  return float(Decimal(repr(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def line(rng: random.Random, rates: list[int], sort_order: int) -> dict[str, object]:
  quantity = rng.choice([1, 2, 3, 10, 1.5, 0.25, 7.75, 40, 0.333])
  unit_price = rng.choice([100, 1250, 99.99, 0.5, 1234.56, 333.33, 12.345, 0])
  discount = rng.choice([None, None, None, 0, 10, 12.5, 33.333])
  gross = ore(quantity * unit_price)
  if discount:
    disc = ore(gross * discount / 100)
    net = ore(gross - disc)
  else:
    net = quantity * unit_price
  line_total = ore(net)
  rate = rng.choice(rates)
  return {
    "id": f"item-{sort_order}",
    "line_type": "product",
    "description": rng.choice(DESCRIPTIONS),
    "quantity": quantity,
    "unit": rng.choice(UNITS),
    "unit_price": unit_price,
    "discount_percent": discount,
    "line_total": line_total,
    "vat_rate": rate,
    "vat_amount": ore(line_total * rate / 100),
    "sort_order": sort_order,
  }


def valid_case(rng: random.Random, n: int) -> dict[str, object]:
  rates = rng.choice([[25], [12], [6], [25, 12], [25, 12, 6]])
  items = [line(rng, rates, i) for i in range(rng.randint(1, 6))]
  if rng.random() < 0.3:
    items.insert(
      rng.randint(0, len(items)),
      {
        "id": "text",
        "line_type": "text",
        "description": "Fritext",
        "quantity": 0,
        "unit": "st",
        "unit_price": 0,
        "line_total": 0,
        "vat_rate": 25,
        "vat_amount": 0,
        "sort_order": 99,
      },
    )
  rng.shuffle(items)
  product = [i for i in items if i["line_type"] != "text"]
  subtotal = ore(sum(float(i["line_total"]) for i in product))  # type: ignore[arg-type]
  vat = ore(sum(float(i["vat_amount"]) for i in product))  # type: ignore[arg-type]
  total = ore(subtotal + vat)
  number = rng.choice([f"{1000 + n}", f"F-2026-{n:04d}", f"2026{n:05d}", f"INV/{n}"])
  invoice: dict[str, object] = {
    "id": f"00000000-0000-4000-8000-{n:012d}",
    "document_type": "invoice",
    "credited_invoice_id": None,
    "is_self_billed": False,
    "invoice_number": number,
    "status": rng.choice(["sent", "draft", "overdue", "paid"]),
    "currency": "SEK",
    "invoice_date": "2026-03-15",
    "due_date": "2026-04-14",
    "delivery_date": rng.choice([None, "2026-03-10", "2026-03-15"]),
    "invoice_marking": rng.choice([None, "", "  ", " Projekt 42 ", "Avd <IT> & ekonomi"]),
    "your_reference": rng.choice(["Anna Andersson", " Bo ", "Ref & co"]),
    "deduction_total": rng.choice([None, 0]),
    "vat_treatment": {25: "standard_25", 12: "reduced_12", 6: "reduced_6"}[rates[0]],
    "subtotal": subtotal,
    "vat_amount": vat,
    "total": total,
    "notes": rng.choice([None, "", "Tack för köpet!", "Betala <senast> & i tid\nRad två"]),
    "ore_rounding": rng.choice([None, True, False]),
    "payment_details": None,
  }
  company: dict[str, object] = {
    "company_name": rng.choice(["Exempel AB", "  Bolag & Co AB ", "Åkeri <Norr> AB"]),
    "org_number": rng.choice([org_number(rng), "556677-8899"]),
    "vat_number": None,
    "address_line1": "Storgatan 1",
    "address_line2": rng.choice([None, "", "Box 12", " c/o Ekonomi "]),
    "postal_code": "111 22",
    "city": "Stockholm",
    "country": rng.choice(["SE", "se"]),
    "email": rng.choice([None, "faktura@example.se", " info@example.se "]),
    "phone": rng.choice([None, "08-123 45 67"]),
    "vat_registered": True,
    "f_skatt": rng.choice([True, False]),
    "entity_type": rng.choice(["aktiebolag", "ekonomisk_forening", "ideell_forening", None]),
    "ore_rounding": rng.choice([None, True, False]),
    "bankgiro": None,
    "plusgiro": None,
    "iban": None,
    "bic": None,
    "invoice_payment_accounts": None,
  }
  digits = "".join(ch for ch in str(company["org_number"]) if ch.isdigit())
  company["vat_number"] = rng.choice([f"SE{digits}01", f"se {digits[:6]}-{digits[6:]} 01"])
  payee = rng.choice(["bankgiro", "plusgiro", "iban_bic", "iban", "iban_badbic", "bad_bankgiro", "accounts", "override"])
  if payee == "bankgiro":
    company["bankgiro"] = bankgiro(rng)
  elif payee == "plusgiro":
    company["plusgiro"] = plusgiro(rng)
  elif payee == "iban_bic":
    company["iban"] = se_iban(rng)
    company["bic"] = rng.choice(["ESSESESS", "swed se ss", "HANDSESSXXX"])
  elif payee == "iban":
    company["iban"] = se_iban(rng)
  elif payee == "iban_badbic":
    company["iban"] = se_iban(rng)
    company["bic"] = "NOTABIC"
  elif payee == "bad_bankgiro":
    company["bankgiro"] = "123-4567"
    company["plusgiro"] = plusgiro(rng)
  elif payee == "accounts":
    company["invoice_payment_accounts"] = {"SEK": {"bankgiro": bankgiro(rng)}}
  else:
    invoice["payment_details"] = {"iban": se_iban(rng), "bic": "NDEASESS"}
  customer: dict[str, object] = {
    "name": rng.choice(["Kund AB", " Köpare & Söner HB "]),
    "customer_type": "swedish_business",
    "org_number": org_number(rng),
    "vat_number": rng.choice([None, "", "SE556000000001"]),
    "address_line1": "Kundvägen 2",
    "address_line2": rng.choice([None, "Plan 3"]),
    "postal_code": "41101",
    "city": "Göteborg",
    "country": "SE",
    "email": rng.choice([None, "ap@kund.se"]),
    "phone": rng.choice([None, "031-11 22 33"]),
  }
  return {"invoice": invoice, "customer": customer, "items": items, "company": company}


def broken(rng: random.Random, n: int) -> dict[str, object]:
  case = valid_case(rng, n)
  invoice, customer, company, items = case["invoice"], case["customer"], case["company"], case["items"]
  assert isinstance(invoice, dict) and isinstance(customer, dict) and isinstance(company, dict) and isinstance(items, list)
  fault = n % 26
  product = next(i for i in items if i["line_type"] != "text")
  if fault == 0:
    invoice["currency"] = "EUR"
  elif fault == 1:
    customer["customer_type"] = "individual"
  elif fault == 2:
    invoice["status"] = "cancelled"
  elif fault == 3:
    invoice["credited_invoice_id"] = "11111111-1111-4111-8111-111111111111"
  elif fault == 4:
    invoice["invoice_number"] = None
  elif fault == 5:
    invoice["vat_treatment"] = "exempt"
  elif fault == 6:
    invoice["deduction_total"] = 1500
  elif fault == 7:
    company["entity_type"] = "enskild_firma"
  elif fault == 8:
    company["vat_number"] = "SE12345"
  elif fault == 9:
    customer["org_number"] = org_number(rng, third=rng.choice([0, 1]))
  elif fault == 10:
    product["unit"] = "styck"
  elif fault == 11:
    product["vat_rate"] = 0
  elif fault == 12:
    product["line_total"] = float(product["line_total"]) + 1
  elif fault == 13:
    product["discount_percent"] = 120
  elif fault == 14:
    product["vat_amount"] = float(product["vat_amount"]) + 0.5
  elif fault == 15:
    customer["country"] = "NO"
  elif fault == 16:
    invoice["invoice_number"] = "9" * 26
  elif fault == 17:
    company["bankgiro"] = company["plusgiro"] = company["iban"] = None
    company["invoice_payment_accounts"] = None
    invoice["payment_details"] = None
  elif fault == 18:
    invoice["invoice_marking"] = None
    invoice["your_reference"] = "   "
  elif fault == 19:
    invoice["due_date"] = "2026-02-30"
  elif fault == 20:
    company["vat_registered"] = False
  elif fault == 21:
    customer["address_line1"] = " "
    customer["name"] = None
  elif fault == 22:
    invoice["total"] = float(invoice["total"]) + 2
  elif fault == 23:
    case["items"] = [i for i in items if i["line_type"] == "text"]
  elif fault == 24:
    invoice["is_self_billed"] = True
    invoice["document_type"] = "quote"
  else:
    company["vat_number"] = None
  return case


# equalOre's boundary: |a - b| <= 0.005 in doubles. A double difference is exactly 0.005 only against a zero (or
# tiny) other side, so these cases zero the line amounts and put the perturbation on one compared field. Each field
# gets 0.005 exactly, one ulp either side, and 0.005 over a non-zero base (which lands just off the boundary).
HALF_ORE = 0.005
BOUNDARY_DELTAS = [HALF_ORE, math.nextafter(HALF_ORE, 1.0), math.nextafter(HALF_ORE, 0.0), -HALF_ORE]
BOUNDARY_FIELDS = ["line_total", "line_vat", "subtotal", "vat_amount", "total", "line_total_base", "vat_base"]


def boundary(rng: random.Random, n: int, field: str, delta: float) -> dict[str, object]:
  case = valid_case(rng, 1000 + n)
  invoice, items = case["invoice"], case["items"]
  assert isinstance(invoice, dict) and isinstance(items, list)
  product = [i for i in items if i["line_type"] != "text"]
  for item in product:
    item.update({"quantity": 1, "unit_price": 0, "discount_percent": None, "line_total": 0, "vat_amount": 0})
  invoice.update({"subtotal": 0, "vat_amount": 0, "total": 0})
  first = product[0]
  rate = float(first["vat_rate"])  # type: ignore[arg-type]
  if field == "line_total":
    first["line_total"] = delta
  elif field == "line_vat":
    first["vat_amount"] = delta
  elif field in ("subtotal", "vat_amount", "total"):
    invoice[field] = delta
  elif field == "line_total_base":
    first.update({"quantity": 3, "unit_price": 33.33, "line_total": 99.99 + delta, "vat_amount": ore(99.99 * rate / 100)})
  else:
    first.update({"quantity": 1, "unit_price": 100, "line_total": 100, "vat_amount": rate + delta})
  return case


def head_case(rng: random.Random, n: int) -> dict[str, object]:
  """What f55bc8614 added: BT-13, article numbers, delivery addresses, deductions as negative quantities, the OCR length
  digit, an imported credit note by its total, and the draft preview."""
  case = valid_case(rng, 2000 + n)
  invoice, company, items = case["invoice"], case["company"], case["items"]
  assert isinstance(invoice, dict) and isinstance(company, dict) and isinstance(items, list)
  invoice["your_reference"] = rng.choice([None, "", " Bo & co "])
  invoice["invoice_marking"] = rng.choice(["PO & 4711", " KST 5 ", "", None])
  company["invoice_show_article_number"] = rng.choice([True, True, False, None, "yes"])
  company["invoice_ocr_length_digit"] = rng.choice([True, False, None])
  for item in items:
    item["article_number"] = rng.choice([None, "", " A-<100> ", "4711"])

  def part(*values: str) -> str | None:
    return rng.choice([None, "", "  ", *values])

  invoice["delivery_address"] = rng.choice(
    [
      None,
      {},
      "Lagergatan 3",
      {
        "name": part("Lager & Co", " Mottagaren "),
        "address_line1": part("Lagergatan 3 <port 2>"),
        "address_line2": part("Port 2"),
        "postal_code": part("415 01"),
        "city": part("Göteborg"),
        "country": part("se", "NO"),
      },
    ]
  )
  invoice["delivery_country"] = rng.choice([None, None, "", "dk"])
  if rng.random() < 0.5:
    rate = next(i["vat_rate"] for i in items if i["line_type"] != "text")
    quantity, unit_price = rng.choice([(-1, 100), (-0.25, 99.99), (0, 0), (5713, 0.1), (1, 571.3), (1, -100)])
    net = ore(quantity * unit_price)
    vat = ore(float(Decimal(repr(net)) * Decimal(str(rate)) / 100))
    items.append(
      {**items[0], "id": "extra", "line_type": "product", "description": "Avdrag", "unit": "st", "quantity": quantity, "unit_price": unit_price}
      | {"discount_percent": None, "line_total": net, "vat_rate": rate, "vat_amount": vat, "sort_order": 50}
    )
    invoice["subtotal"] = ore(float(invoice["subtotal"]) + net)
    invoice["vat_amount"] = ore(float(invoice["vat_amount"]) + vat)
    invoice["total"] = ore(float(invoice["subtotal"]) + float(invoice["vat_amount"]))
  if n % 3 == 0:
    case["preview"] = True
    invoice["invoice_number"] = rng.choice([None, "", " ", invoice["invoice_number"]])
  if n % 20 == 0:
    invoice["total"] = -500
  return case


def main() -> None:
  rng = random.Random(SEED)
  cases = [[valid_case(rng, n)] for n in range(400)] + [[broken(rng, n)] for n in range(260)]
  pairs = [(f, d) for f in BOUNDARY_FIELDS for d in BOUNDARY_DELTAS]
  cases += [[boundary(rng, i, field, delta)] for i, (field, delta) in enumerate(pairs)]
  cases += [[head_case(rng, n)] for n in range(400)]
  OUT.mkdir(parents=True, exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "peppol.cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    subprocess.run(
      [
        "node",
        str(RUN),
        "src/lib/invoices/peppol-bis-billing.ts",
        "generatePeppolBisBillingInvoice",
        str(inputs),
        "--out",
        str(OUT / "peppol_bis_billing.expected.json.gz"),
      ],
      check=True,
    )


if __name__ == "__main__":
  main()
