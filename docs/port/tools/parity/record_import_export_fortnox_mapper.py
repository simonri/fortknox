"""Record the Fortnox mapper's parity fixtures from Accounted (PLAN 6.2; import_export.api.14).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_fortnox_mapper.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (import_export_fortnox_mapper_oracle.ts) | Python         |
| ------------------------------ | ------------------------------------------- | -------------- |
| fortnox_mapper                 | src/lib/providers/fortnox/mapper.ts         | fortnox_mapper |
| source_voucher                 | src/lib/providers/source-voucher.ts         | source_voucher |

A sales invoice's Total and Balance and a voucher row's Debit and Credit are numbers, as Fortnox serialises them: the TS
passes a text there on unread. Deterministic: a re-record against the same Accounted commit reproduces every file byte for
byte.
"""

import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
AMOUNTS = [0, 1000, 1250, 1250.5, 0.1, 0.004, 1999.99, -1250, -0.1, 333.33, 10.075, None]
LOOSE_AMOUNTS = [*AMOUNTS, "1000.00", "250.50", "0.00", "-10", "", " 7 ", "n/a"]
RATES = [25, 25, 12, 6, 0, 0.25, "25", None]
TEXTS = ["Kund AB", "", None, " Å  "]
IDS = [1, "1000", "", 0, None, " 7 ", "0"]
TERMS = ["30", 30, "0", "", "K", "30D", None, 10.5, " 14 ", "999", 365, "366", -5]
ORG = ["556055-1234", "", None]
DATES = ["2026-02-11", None]
CURRENCIES = ["SEK", "EUR", None]
FLAGS = [True, False, False, "true", None]
CREDIT_FLAGS = [*[False] * 6, None, True, "true", " True ", "false", 1]
SERIES = ["A", "b", " d ", "", None, 5]
NUMBERS = [12, "41", 0, "0", "x", " 7 ", 1.5, -3, "1234567890", None]
EMAILS = ["a@example.test; b@example.test, A@EXAMPLE.test", ["a@example.test", 5, "b@example.test\nc@example.test"], "", " ; ", None, 5, []]

type Raw = dict[str, object]


def fields(rng: random.Random, **choices: list[object]) -> Raw:
  """Each key absent once in five, so undefined and null are both met."""
  return {key: rng.choice(values) for key, values in choices.items() if rng.random() < 0.8}


def maybe(rng: random.Random, key: str, make: Callable[[], object]) -> Raw:
  return rng.choice([{}, {key: None}, *[{key: make()}] * 6])


def address(rng: random.Random) -> Raw:
  keys = ("Address1", "Address2", "City", "ZipCode", "CountryCode", "Country", "YourReference", "EmailInvoice", "Email", "Phone1", "Phone", "Phone2")
  return fields(rng, **dict.fromkeys(keys, TEXTS))


def document(rng: random.Random, amounts: list[object]) -> Raw:
  raw = fields(rng, Total=amounts, Balance=amounts, FullyPaid=FLAGS, Booked=FLAGS, Sent=FLAGS, Credit=CREDIT_FLAGS)
  raw |= fields(rng, Currency=CURRENCIES, InvoiceDate=DATES, DueDate=DATES, OrganisationNumber=ORG, VoucherSeries=SERIES, VoucherNumber=NUMBERS)
  if rng.random() < 0.1:
    raw[rng.choice(["Cancel", "Cancelled"])] = rng.choice(FLAGS)
  if rng.random() < 0.6:
    raw["Net"] = rng.choice(LOOSE_AMOUNTS)
  if rng.random() < 0.6:
    raw["TotalVAT"] = rng.choice(LOOSE_AMOUNTS)
  return raw | {"@LastModified": rng.choice(DATES)}


def sales_row(rng: random.Random) -> Raw:
  raw = fields(rng, RowId=IDS, Description=TEXTS, DeliveredQuantity=["14", 2, "", None], Unit=["h", "", None], Price=LOOSE_AMOUNTS)
  raw |= fields(rng, Total=LOOSE_AMOUNTS, VAT=RATES, AccountNumber=[3041, "3041", None], ArticleNumber=["A-1", None])
  for key in ("TotalExcludingVAT", "PriceExcludingVAT"):
    if rng.random() < 0.3:
      raw[key] = rng.choice(LOOSE_AMOUNTS)
  return raw


def sales_invoice(rng: random.Random) -> Raw:
  raw = document(rng, AMOUNTS) | address(rng) | fields(rng, DocumentNumber=IDS, CreditInvoiceReference=IDS, CompanyName=TEXTS, CustomerName=TEXTS)
  raw |= fields(rng, TermsOfPayment=TERMS, Remarks=TEXTS, YourOrderNumber=TEXTS, VATIncluded=[True, True, False, "true", None])
  for key in ("Freight", "FreightVAT", "AdministrationFee", "AdministrationFeeVAT"):
    if rng.random() < 0.4:
      raw[key] = rng.choice(LOOSE_AMOUNTS)
  return raw | maybe(rng, "InvoiceRows", lambda: [sales_row(rng) for _ in range(rng.randrange(4))])


def supplier_row(rng: random.Random) -> Raw:
  raw = fields(rng, RowId=IDS, Description=TEXTS, Quantity=[2, 0.5, None], Price=AMOUNTS, Total=LOOSE_AMOUNTS, VAT=RATES)
  return raw | fields(rng, Account=[5410, "2440", 0, None], ArticleNumber=["A-1", None])


def voucher_reference(rng: random.Random) -> Raw:
  kinds = ["SUPPLIERINVOICE", "SUPPLIERINVOICE", "SUPPLIERPAYMENT", None]
  return fields(rng, Series=SERIES, Number=NUMBERS, Year=[10], ReferenceType=kinds)


def supplier_invoice(rng: random.Random) -> Raw:
  raw = document(rng, LOOSE_AMOUNTS) | fields(rng, GivenNumber=IDS, InvoiceNumber=IDS, CreditReference=IDS, SupplierName=TEXTS, OCR=TEXTS)
  raw |= maybe(rng, "SupplierInvoiceRows", lambda: [supplier_row(rng) for _ in range(rng.randrange(4))])
  if rng.random() < 0.5:
    raw["Vouchers"] = rng.choice([None, *[[voucher_reference(rng) for _ in range(rng.randrange(3))]] * 6])
  return raw


def register(rng: random.Random) -> Raw:
  raw = address(rng) | fields(rng, CustomerNumber=IDS, SupplierNumber=IDS, Name=TEXTS, OrganisationNumber=ORG, Type=["PRIVATE", "COMPANY", None])
  raw |= fields(rng, Active=FLAGS, VATNumber=TEXTS, TermsOfPayment=TERMS, Comments=TEXTS, EmailInvoiceCC=EMAILS, EmailInvoiceBCC=EMAILS)
  keys = ("BankAccountNumber", "ClearingNumber", "BG", "PG", "IBAN", "BIC", "Currency", "PreDefinedAccount")
  return raw | fields(rng, **dict.fromkeys(keys, [" 1234-5 ", "123-4567", "", "  ", None, 5])) | {"@LastModified": rng.choice(DATES)}


def journal(rng: random.Random) -> Raw:
  raw = fields(rng, VoucherSeries=["A", "", None, 5], VoucherNumber=[12, "12", None], VoucherSeriesDescription=TEXTS, Description=TEXTS)
  rows = [
    fields(rng, Account=[1930, "2440", None], AccountDescription=TEXTS, Debit=AMOUNTS, Credit=AMOUNTS, TransactionDate=DATES, Description=TEXTS)
    for _ in range(rng.randrange(4))
  ]
  return raw | fields(rng, TransactionDate=DATES, Year=[3, "3", "", "x", None]) | maybe(rng, "VoucherRows", lambda: rows)


def account(rng: random.Random) -> Raw:
  number = rng.choice([1000, 1999, 2000, 2999, 3000, 3999, 4000, 8999, 9000, 99])
  raw = fields(rng, Number=[number, str(number), "x", None], Description=TEXTS, VATCode=["MP1", "", None], Active=FLAGS, SRU=[7281, "7281", 0, None])
  return raw | fields(rng, BalanceBroughtForward=AMOUNTS, BalanceCarriedForward=AMOUNTS)


def company(rng: random.Random) -> Raw:
  keys = ("CompanyName", "Address", "City", "ZipCode", "Country", "Email", "Phone1", "WWW")
  return fields(rng, OrganizationNumber=ORG, **dict.fromkeys(keys, TEXTS))


CASES: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (sales_invoice, 2000),
  "supplierInvoice": (supplier_invoice, 1500),
  "customer": (register, 500),
  "supplier": (register, 500),
  "journal": (journal, 400),
  "account": (account, 400),
  "company": (company, 200),
  "notOpen": (supplier_invoice, 500),
  "settled": (supplier_invoice, 300),
}
REFERENCES = [
  *["A329", "A 329", "a-329", " B12 ", "329", 329, "Å1", "ÖÄÅö - 5", "ABCDE1", "A", "A329B", "12.5", 3.5, "0", 0, -5, "-5", "", None, True, [], {}],
  *["A\u00a07", "\ufeffA7", "A\x1c7", "\u0661", "123456789", "1234567890", "A--7", "00012"],
]


def main() -> None:
  rng = random.Random(20261228)
  fixtures: list[tuple[str, str, list[list[object]]]] = [
    ("fortnox_mapper", "fortnox", [[name, make(rng)] for name, (make, count) in CASES.items() for _ in range(count)]),
    ("source_voucher", "voucher", [[value, series] for value in REFERENCES for series in ("A", " ö ", "", None, 5)]),
  ]
  with tempfile.TemporaryDirectory() as directory:
    for fixture, export, cases in fixtures:
      inputs = Path(directory) / f"{fixture}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
      module = "parity:import_export_fortnox_mapper_oracle.ts"
      command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{fixture}.expected.json.gz")]
      subprocess.run(command, check=True)


if __name__ == "__main__":
  main()
