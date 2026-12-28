"""Record the Bokio and Briox mappers' parity fixtures from Accounted (PLAN 6.2; import_export.api.13).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_bokio_briox.py   # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (import_export_bokio_briox_oracle.ts)     | Python                  |
| ------------------------------ | -------------------------------------------- | ----------------------- |
| bokio_mapper                   | src/lib/providers/bokio/mapper.ts            | bokio_mapper            |
| briox_mapper                   | src/lib/providers/briox/mapper.ts            | briox_mapper            |
| bokio_supplier_evidence        | src/lib/providers/bokio/supplier-evidence.ts | bokio_supplier_evidence |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
AMOUNTS = [0, 1000, 1250, 1250.5, 0.1, 0.3, 1999.99, -1250, -0.1, 333.33, 10.075, None]
LOOSE_AMOUNTS = [*AMOUNTS, "1000.00", "250.50", "0.00", "-10", "", " 7 ", "n/a"]
RATES = [25, 12, 6, 0, 0.25, "25", None]
TEXTS = ["Kund AB", "", None, " Å  "]
IDS = [1, "1000", "", 0, None, 5.5, "8f2c1d3e", " 7 "]
TERMS = ["30", 30, "", "x", None, 10.5, " 14 "]
ORG = ["556055-1234", "", None]
DATES = ["2026-02-11", None]
CURRENCIES = ["SEK", "EUR", None]
BOKIO_STATUSES = ["draft", "published", "paid", "overPaid", "underPaid", "overdue", "credited", "credit", "cancelled", "other", None]
BRIOX_STATUSES = ["draft", "paid", "cancelled", "credited", "booked", "sent", "overdue", "other", None]
UNITS = ["unspecified", "piece", "hour", "mile", "meterSquared", "words", "lightyear", "custom", "", 5, None]
CUSTOM_UNITS = ["  förp  ", "x" * 40, "a \t b", "x" * 31 + " yz", "\ufeffst\x85k", 5, None]
FLAGS = [True, False, False, "true", None]
NON_OBJECTS = ["bankgiro 123", "", 5, 0, True, False, [], [{"type": "bankgiro", "id": "x", "name": "Kund AB"}]]

type Raw = dict[str, object]


def fields(rng: random.Random, **choices: list[object]) -> Raw:
  """Each key absent once in five, so undefined and null are both met."""
  return {key: rng.choice(values) for key, values in choices.items() if rng.random() < 0.8}


def maybe(rng: random.Random, key: str, make: Callable[[], object]) -> Raw:
  return rng.choice([{}, {key: None}, *[{key: make()}] * 6])


def maybe_object(rng: random.Random, key: str, make: Callable[[], Raw]) -> Raw:
  """As `maybe`, and now and then a value that is no object, whose fields the TS reads as undefined."""
  return {key: rng.choice(NON_OBJECTS)} if rng.random() < 0.15 else maybe(rng, key, make)


def bokio_line(rng: random.Random) -> Raw:
  raw = fields(rng, id=[*range(1, 9), "x", None, 2.5], itemType=["salesItem", "descriptionOnlyItem", "other", None], description=TEXTS)
  return raw | fields(rng, quantity=[1, 2, 0.5, 7.25, "3", None], unitPrice=LOOSE_AMOUNTS, taxRate=RATES, unitType=UNITS, customUnitType=CUSTOM_UNITS)


def bokio_lines(rng: random.Random) -> list[Raw]:
  lines = [bokio_line(rng) for _ in range(rng.randrange(5))]
  start = rng.randrange(100, 200)
  match rng.randrange(4):
    case 0:
      return [{**line, "id": start - index} for index, line in enumerate(lines)]
    case 1:
      return [{**line, "id": start + index} for index, line in enumerate(lines)]
  return lines


def bokio_document(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, invoiceNumber=IDS, invoiceDate=DATES, dueDate=DATES, currency=CURRENCIES, status=BOKIO_STATUSES)
  raw |= fields(rng, totalAmount=AMOUNTS, paidAmount=AMOUNTS, remainingAmount=LOOSE_AMOUNTS, ocrNumber=TEXTS)
  if rng.random() < 0.6:
    raw[rng.choice(["totalTax", "totalVat", "vatAmount", "taxAmount"])] = rng.choice([250, "250.10", 0, "", None, "x", 0.1])
  for key in ("customerRef", "supplierRef", "journalEntryRef"):
    raw |= maybe_object(rng, key, lambda: fields(rng, id=IDS, name=TEXTS))
  return raw | maybe(rng, "lineItems", lambda: bokio_lines(rng))


def bokio_credit_note(rng: random.Random) -> Raw:
  raw = bokio_document(rng) | fields(rng, creditDate=DATES)
  return raw | maybe_object(rng, "invoiceRef", lambda: fields(rng, id=IDS, invoiceNumber=IDS))


def bokio_sales_invoice(rng: random.Random) -> Raw:
  return bokio_document(rng) if rng.random() < 0.8 else bokio_credit_note(rng)


def bokio_address(rng: random.Random) -> Raw:
  return fields(rng, line1=TEXTS, line2=TEXTS, city=TEXTS, postalCode=TEXTS, country=["SE", None])


def bokio_register(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, name=TEXTS, type=["company", "private", "person", None], orgNumber=ORG, vatNumber=TEXTS, paymentTerms=TERMS)
  raw |= fields(rng, currency=["SEK", " EUR ", "", None, 5]) | maybe(rng, "address", lambda: bokio_address(rng))
  contacts = [fields(rng, name=TEXTS, email=TEXTS, phone=TEXTS, isDefault=[True, False, None]) for _ in range(rng.randrange(4))]
  raw |= maybe(rng, "contactsDetails", lambda: contacts)
  details = fields(rng, type=["bankgiro", "plusgiro", "transfer", "internationalPayment", "other", None])
  keys = ("bankgiroNumber", "plusgiroNumber", "clearingNumber", "accountNumber", "iban", "bic")
  details |= fields(rng, **dict.fromkeys(keys, [" 1234-5678 ", "12345-6", "", "  ", None, 5]))
  return raw | maybe_object(rng, "paymentDetails", lambda: details)


def bokio_journal(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, journalEntryNumber=["V12", None], number=[12, None], title=TEXTS, date=DATES, createdAt=DATES)
  items = [
    fields(rng, account=[1930, None], accountNumber=["2440", None], debit=AMOUNTS, credit=AMOUNTS, description=TEXTS) for _ in range(rng.randrange(4))
  ]
  return raw | maybe(rng, "items", lambda: items)


def account_number(rng: random.Random) -> list[object]:
  number = rng.choice([1000, 1999, 2000, 2999, 3000, 3999, 4000, 8999, 9000, 99])
  return [number, str(number), "x", None]


def bokio_account(rng: random.Random) -> Raw:
  numbers = account_number(rng)
  raw = fields(rng, account=numbers, accountNumber=numbers, number=numbers, name=TEXTS)
  return raw | fields(rng, isActive=[True, False, None], accountBalance=[*AMOUNTS, "10.5"])


def bokio_company(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, name=TEXTS, organizationNumber=ORG, vatNumber=TEXTS, currency=CURRENCIES)
  return raw | maybe(rng, "address", lambda: bokio_address(rng))


def briox_invoice(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, invoice_number=IDS, invoice_date=DATES, due_date=DATES, currency_code=CURRENCIES, status=BRIOX_STATUSES)
  raw |= fields(rng, total_amount=LOOSE_AMOUNTS, balance=LOOSE_AMOUNTS, fully_paid=FLAGS, booked=FLAGS, sent=FLAGS)
  raw |= fields(rng, customer_name=TEXTS, customer_org_number=ORG, supplier_name=TEXTS, supplier_org_number=ORG, ocr=TEXTS, modified_date=DATES)
  raw |= fields(rng, payment_terms=TERMS, remarks=TEXTS, your_reference=TEXTS, your_order_number=TEXTS)
  if rng.random() < 0.5:
    raw["net_amount"] = rng.choice(LOOSE_AMOUNTS)
  if rng.random() < 0.5:
    raw[rng.choice(["vat_amount", "total_vat", "vat"])] = rng.choice(LOOSE_AMOUNTS)
  return raw | maybe(rng, "rows", lambda: [briox_row(rng) for _ in range(rng.randrange(4))])


def briox_row(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, description=TEXTS, quantity=["10", 2, "", None], unit=["h", "", None], price=LOOSE_AMOUNTS, total=LOOSE_AMOUNTS)
  return raw | fields(rng, vat_rate=RATES, account_number=[3041, "3041", None], article_number=["A-1", None])


def briox_register(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, customer_number=IDS, supplier_number=IDS, name=TEXTS, org_number=ORG, type=["private", "company", None], active=FLAGS)
  raw |= fields(rng, vat_number=TEXTS, payment_terms_days=TERMS, note=TEXTS, modified_date=DATES, bank_account=TEXTS, bank_giro=TEXTS, plus_giro=TEXTS)
  keys = ("address1", "address", "address2", "city", "zip_code", "postal_code", "country", "email", "phone")
  return raw | fields(rng, **dict.fromkeys(keys, TEXTS))


def briox_journal(rng: random.Random) -> Raw:
  raw = fields(rng, id=IDS, journal_number=IDS, series=["A", "", 1, None], descr=TEXTS, description=TEXTS, year=[2025, "2025", None])
  raw |= fields(rng, financial_year=[2024, None], transactiondate=DATES, journal_date=DATES, date=DATES)
  rows = [
    fields(rng, account=[1930, None], account_number=["2440", None], account_name=TEXTS, debit=LOOSE_AMOUNTS, credit=LOOSE_AMOUNTS)
    | fields(rng, transactiondate=DATES, transaction_date=DATES, transactioninfo=TEXTS, description=TEXTS)
    for _ in range(rng.randrange(4))
  ]
  return raw | maybe(rng, "journal_rows", lambda: rows) | maybe(rng, "journalrows", lambda: rows[:1])


def briox_account(rng: random.Random) -> Raw:
  numbers = account_number(rng)
  raw = fields(rng, id=numbers, account_number=numbers, number=numbers, description=TEXTS, name=TEXTS)
  return raw | fields(rng, active=["1", "0", 1, 0, True, False, None], vat_code=["10", 5, None], incoming_balance=LOOSE_AMOUNTS)


def briox_company(rng: random.Random) -> Raw:
  account = fields(rng, database_label=TEXTS, organization_number=ORG, email=TEXTS, phone=TEXTS, website=TEXTS)
  address = fields(rng, **dict.fromkeys(("addressline1", "addressline2", "city", "zip", "countrycode", "country"), TEXTS))
  account |= maybe(rng, "address", lambda: address)
  info = fields(rng, company_name=TEXTS, email=TEXTS, phone=TEXTS) | maybe(rng, "accounts", lambda: rng.choice([[], [None], [account], [account, {}]]))
  return info if rng.random() < 0.2 else {"info": rng.choice([info, info, info, None])}


BOKIO: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (bokio_sales_invoice, 1500),
  "creditNote": (bokio_credit_note, 700),
  "supplierInvoice": (bokio_document, 1000),
  "customer": (bokio_register, 400),
  "supplier": (bokio_register, 400),
  "journal": (bokio_journal, 300),
  "account": (bokio_account, 300),
  "company": (bokio_company, 200),
}
BRIOX: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (briox_invoice, 1500),
  "supplierInvoice": (briox_invoice, 1000),
  "customer": (briox_register, 400),
  "supplier": (briox_register, 400),
  "journal": (briox_journal, 400),
  "account": (briox_account, 400),
  "company": (briox_company, 300),
}


def evidence(rng: random.Random) -> list[object]:
  """Mostly invoices whose voucher adds up, each broken in at most a couple of ways."""
  nets = [rng.choice([1000, 500, 100, 571.3, 0.1, 0.3, 0]) for _ in range(rng.choice([0, 1, 1, 1, 2, 2, 3]))]
  rates = [rng.choice([25, 25, 12, 6, 0]) for _ in nets]
  vat = round(sum(net * rate / 100 for net, rate in zip(nets, rates, strict=True)) + 1e-9, 2)
  total = round(sum(nets) + vat, 2)
  hidden = rng.choice([0, 0, 0.5, 1])
  lines = [
    {"description": "Purchase", "quantity": 1, "unitPrice": net, "taxRate": None if rng.random() < hidden else rate}
    for net, rate in zip(nets, rates, strict=True)
  ]
  if lines and rng.random() < 0.1:
    lines[0] |= rng.choice([{"quantity": None}, {"unitPrice": None}, {"quantity": -1}, {"taxRate": -5}, {"unitPrice": -100}])
  raw = {"id": "invoice", "invoiceNumber": "1001", "invoiceDate": "2025-12-20", "currency": rng.choice(["SEK"] * 9 + ["EUR"]), "lineItems": lines}
  raw["totalAmount"] = rng.choice([total] * 8 + [round(total + 0.01, 2), -total])
  if rng.random() < 0.15:
    return [raw, None]
  cost, deducted = round(total - vat, 2), vat
  if rng.random() < 0.15:
    cost, deducted = round(cost + vat / 2, 2), round(vat / 2, 2)
  payable = rng.choice(["2440", "2440", "2441", "1930", "2890"])
  items = [("4000", cost, 0), (rng.choice(["2641", "2641", "2640", "2645"]), deducted, 0), (payable, 0, total)]
  match rng.randrange(12):
    case 0:
      items = [("2440", total, 0), ("1930", 0, total)]
    case 1:
      items += [("2645", 25, 0), ("2614", 0, 25)]
    case 2:
      items[2] = ("2440", 0, round(total + 5, 2))
    case 3:
      items.append(rng.choice([("193", 0, 0), ("1930", None, 0), ("1930", 5, -5), ("2440", 0, 0)]))
    case 4:
      items = []
    case 5:
      items = [("4000", total, 0), ("2641", 0, 50), ("4000", 50, 0), (payable, 0, total)]
  ids = [None] * 12
  entry = {"id": "entry", "series": "V", "number": 1, "date": "2026-01-02"}
  entry |= {"reversingJournalEntryId": rng.choice([*ids, "r"]), "reversedByJournalEntryId": rng.choice([*ids, "r"])}
  return [raw, entry | {"items": [{"account": account, "debit": debit, "credit": credit} for account, debit, credit in items]}]


def main() -> None:
  rng = random.Random(20261228)
  fixtures: list[tuple[str, str, list[list[object]]]] = [
    ("bokio_mapper", "bokio", [[name, make(rng)] for name, (make, count) in BOKIO.items() for _ in range(count)]),
    ("briox_mapper", "briox", [[name, make(rng)] for name, (make, count) in BRIOX.items() for _ in range(count)]),
    ("bokio_supplier_evidence", "evidence", [evidence(rng) for _ in range(2500)]),
  ]
  with tempfile.TemporaryDirectory() as directory:
    for fixture, export, cases in fixtures:
      inputs = Path(directory) / f"{fixture}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
      module = "parity:import_export_bokio_briox_oracle.ts"
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{fixture}.expected.json.gz")]
      subprocess.run(command, check=True)


if __name__ == "__main__":
  main()
