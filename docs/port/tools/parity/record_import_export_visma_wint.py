"""Record the Visma and WINT mappers' parity fixtures from Accounted (PLAN 6.2; import_export.api.15).

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_visma_wint.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (import_export_visma_wint_oracle.ts)           | Python                        |
| ------------------------------ | ------------------------------------------------- | ----------------------------- |
| visma_mapper                   | src/lib/providers/visma/mapper.ts and housework.ts | visma_mapper, visma_housework |
| wint_mapper                    | src/lib/providers/wint/mapper.ts                  | wint_mapper                   |

The company mappers of both are company_information.py's. An amount the TS casts without reading (Visma's TotalAmount,
UnitPrice, DebetAmount) is a number here, as Visma serialises it: the TS passes a text there on unread. Deterministic: a
re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export"
AMOUNTS = [0, 0, 1000, 1250, 1250.5, 0.1, 0.004, 1999.99, -1250, -0.1, 333.33, 10.075, None]
LOOSE_AMOUNTS = [*AMOUNTS, "1000.00", "250.50", "0.00", "-10", "", " 7 ", "n/a"]
REMAINING = [0, 0, 500, 1250, -10, "0", "500", None]
RATES = [25, 25, 12, 6, 0, 0.25, "25", None]
TEXTS = ["Kund AB", "", None, " Å  "]
LOOSE_TEXTS = [*TEXTS, 5]
IDS = [1, "1000", "", 0, None, " 7 ", "0"]
ORG = ["556055-1234", "", None]
DATES = ["2026-02-11", "2026-02-11T10:00:00", "", None]
CURRENCIES = ["SEK", "SEK", "sek", "", "EUR", "EUR", "usd", None]
FLAGS = [True, False, False, "true", None]
VOUCHERS = ["A329", "b 12", "41", 7, 0, "n/a", "", None]

type Raw = dict[str, object]


def fields(rng: random.Random, **choices: list[object]) -> Raw:
  """Each key absent once in five, so undefined and null are both met."""
  return {key: rng.choice(values) for key, values in choices.items() if rng.random() < 0.8}


def rows(rng: random.Random, make: Callable[[random.Random], Raw]) -> Raw:
  return rng.choice([{}, {"Rows": None}, *[{"Rows": [make(rng) for _ in range(rng.randrange(4))]}] * 6])


def visma_document(rng: random.Random, statuses: list[object]) -> Raw:
  raw = fields(rng, Id=IDS, InvoiceNumber=IDS, InvoiceDate=DATES, DueDate=DATES, CurrencyCode=CURRENCIES, TotalAmount=AMOUNTS, VoucherNumber=VOUCHERS)
  raw |= fields(rng, TotalVatAmount=LOOSE_AMOUNTS, PaymentDate=DATES, ModifiedUtc=DATES, IsCreditInvoice=[*[False] * 5, True, "true", None])
  for key in ("RemainingAmount", "RemainingAmountInvoiceCurrency"):
    if rng.random() < 0.6:
      raw[key] = rng.choice(REMAINING)
  if rng.random() < 0.7:
    raw["PaymentStatus"] = rng.choice(statuses)
  return raw


def visma_sales_row(rng: random.Random) -> Raw:
  raw = fields(rng, LineNumber=IDS, Text=TEXTS, Quantity=[2, 0.5, 0, None], UnitAbbreviation=["st", "", None], UnitPrice=AMOUNTS, AmountNoVat=LOOSE_AMOUNTS)
  raw |= fields(rng, PercentVat=RATES, AccountNumber=[3041, "3041", None], ArticleNumber=["A-1", None], IsTextRow=[*[False] * 6, True, None])
  raw |= fields(rng, IsWorkCost=[True, True, False, "true", None], WorkCostType=[*range(31), "9", 99, 1.5, None])
  return raw | fields(rng, GreenTechnologyType=[0, 1, 2, 3, 4, "2", None], WorkHours=[4, 3.5, "8", 0, None], MaterialCosts=LOOSE_AMOUNTS)


def person(rng: random.Random) -> object:
  return rng.choice([None, "x", *[fields(rng, Ssn=["197001011234", " 197202022345 ", "", 5, None], Amount=LOOSE_AMOUNTS)] * 8])


def visma_sales_invoice(rng: random.Random) -> Raw:
  raw = visma_document(rng, [0, 1, 1, 2, 3, "0", None]) | fields(rng, InvoiceCustomerName=TEXTS, CreatedUtc=DATES, IsBooked=FLAGS)
  raw |= fields(rng, TotalAmountInvoiceCurrency=LOOSE_AMOUNTS, TotalVatAmountInvoiceCurrency=LOOSE_AMOUNTS, IsCancelled=[*[False] * 8, True, None])
  if rng.random() < 0.7:
    raw |= fields(rng, RotReducedInvoicingType=[0, 1, 1, 2, 2, "1", 3, None], RotReducedInvoicingAmount=LOOSE_AMOUNTS, UsesGreenTechnology=FLAGS)
    raw |= fields(rng, RotReducedInvoicingPropertyName=LOOSE_TEXTS, RotReducedInvoicingOrgNumber=ORG, RotPropertyType=[0, 1, 2, "1", None])
    raw |= fields(rng, TaxDeductionStatus=[0, 1, 2, 3, 4, "2", None], Persons=[None, "x", *[[person(rng) for _ in range(rng.randrange(4))]] * 6])
  return raw | rows(rng, visma_sales_row)


def visma_supplier_row(rng: random.Random) -> Raw:
  raw = fields(rng, LineNumber=IDS, TransactionText=TEXTS, Quantity=[2, 0.5, None], AccountNumber=[4000, "2440", 0, None])
  return raw | fields(rng, DebetAmount=AMOUNTS, CreditAmount=AMOUNTS)


def visma_supplier_invoice(rng: random.Random) -> Raw:
  raw = visma_document(rng, [*range(3, 18), "6", None]) | fields(rng, SupplierName=TEXTS, Status=[0, 1, 1, 1, 2, None])
  return raw | rows(rng, visma_supplier_row)


def visma_register(rng: random.Random) -> Raw:
  raw = fields(rng, Id=IDS, CustomerNumber=IDS, SupplierNumber=IDS, Name=TEXTS, CorporateIdentityNumber=ORG, IsActive=FLAGS, IsPrivatePerson=FLAGS)
  keys = ("InvoiceAddress1", "InvoiceAddress2", "InvoiceCity", "InvoicePostalCode", "InvoiceCountryCode", "Address1", "Address2", "City", "PostalCode")
  raw |= fields(rng, **dict.fromkeys((*keys, "CountryCode", "ContactPersonName", "EmailAddress", "Telephone", "MobilePhone"), LOOSE_TEXTS))
  terms = fields(rng, TermsOfPaymentTypeId=[0, 0, 0, 1, "0", None], NumberOfDays=[0, 20, 30, 365, 366, -1, 1.5, "30", None])
  raw |= fields(rng, TermsOfPayment=[None, "30", *[terms] * 6], EmailAddresses=[None, "a@example.test", [], [" a@example.test ", " ", 5, "b@example.test"]])
  raw |= fields(rng, **dict.fromkeys(("VatNumber", "Note", "BankAccountNumber", "Clearing", "BankgiroNumber", "PlusgiroNumber"), LOOSE_TEXTS))
  return raw | fields(rng, BankIban=LOOSE_TEXTS, BankBic=LOOSE_TEXTS, CurrencyCode=["EUR", "", None], ChangedUtc=DATES, ModifiedUtc=DATES)


def visma_journal(rng: random.Random) -> Raw:
  raw = fields(rng, Id=IDS, VoucherNumber=["A12", None], Number=[12, None], Description=TEXTS, VoucherDate=DATES)
  row_fields = {"AccountNumber": [1930, "2440", None], "AccountName": TEXTS, "DebitAmount": AMOUNTS, "CreditAmount": AMOUNTS, "Description": TEXTS}
  return raw | rows(rng, lambda rng: fields(rng, **row_fields))


def account(rng: random.Random) -> Raw:
  number = rng.choice([99, 1000, 1999, 2000, 2099, 2100, 2999, 3000, 3999, 4000, 8299, 8300, 8399, 8400, 8999, 9000])
  raw = fields(rng, Number=[number, str(number), "x", None], Name=TEXTS, VatCodeId=["v1", 5, None], IsActive=FLAGS)
  return raw | fields(rng, SRU=[7281, "7281", 0, None], Ib=[50000.505, -1.005, "10.5", "x", 0, None])


def visma_company(rng: random.Random) -> Raw:
  keys = ("Name", "Address1", "City", "PostalCode", "CountryCode", "Email", "Phone", "CurrencyCode")
  return fields(rng, CorporateIdentityNumber=ORG, **dict.fromkeys(keys, TEXTS))


def wint_address(rng: random.Random) -> list[object]:
  return [None, {}, *[fields(rng, Street1=TEXTS, Street2=TEXTS, City=TEXTS, ZipCode=TEXTS, CountryCode=TEXTS)] * 4]


def wint_row(rng: random.Random) -> Raw:
  raw = fields(rng, Id=IDS, Description=TEXTS, Quantity=LOOSE_AMOUNTS, UnitPrice=LOOSE_AMOUNTS, Vat=RATES, ArticleId=[7, "A-1", None])
  if rng.random() < 0.3:
    raw |= fields(rng, OverriddenDescription=TEXTS, OverriddenUnitPrice=LOOSE_AMOUNTS, OverriddenVat=RATES)
  return raw | fields(rng, Unit=[None, {}, {"Text": "tim"}, {"Text": None}])


def wint_sales_invoice(rng: random.Random) -> Raw:
  statuses = ["NotSent", "NotSent", "Unpaid", "Unpaid", "OverdueReminderSent", "OverdueReminderNotSent", "Paid", "Cancelled", "Collection", "Expires", None]
  payment_states = ["Unpaid", "Unpaid", "Paid", "OverdueSoon", "Overdue", "PartiallyPaid", "PartiallyPaidOverdue", None]
  raw = fields(rng, Id=IDS, SerialNumber=[1007, "1007", 0, -1, None], Status=statuses, PaymentState=payment_states, CreditStatus=[*["Regular"] * 5, "Credited", None])
  raw |= fields(rng, PostingDate=DATES, DueDate=DATES, DeliveryDate=DATES, PaymentDate=DATES, LastUpdated=DATES, Currency=CURRENCIES)
  raw |= fields(rng, TotalAmount=LOOSE_AMOUNTS, TotalTax=LOOSE_AMOUNTS, LeftToPay=LOOSE_AMOUNTS, CustomerName=TEXTS, CustomerOrgNo=ORG)
  return raw | fields(rng, PaymentTerms=[30, "30", 0, None], Notes=TEXTS, CustomerReference=TEXTS) | rows(rng, wint_row)


def wint_customer(rng: random.Random) -> Raw:
  raw = fields(rng, Id=IDS, Name=TEXTS, OrgNumber=ORG, Type=["Company", "PrivatePerson", None], VatNumber=TEXTS, EmailAddress=TEXTS, PhoneNumber=TEXTS)
  raw |= fields(rng, BillingAddress=wint_address(rng), DeliveryAddress=wint_address(rng), Inactive=FLAGS)
  return raw | fields(rng, PaymentTerms=[30, "30", 0, "", "x", None], LastUpdated=DATES)


def wint_company(rng: random.Random) -> Raw:
  years = [None, [], [{"Start": "2026-01-01T00:00:00"}, {"Start": "2025-01-01T00:00:00"}], [{"Start": None}], [{}]]
  return fields(rng, Name=TEXTS, Org=ORG, Url=["https://bolaget.se", "", None], FinancialYears=years)


VISMA: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (visma_sales_invoice, 2500),
  "supplierInvoice": (visma_supplier_invoice, 1500),
  "customer": (visma_register, 500),
  "supplier": (visma_register, 400),
  "journal": (visma_journal, 300),
  "account": (account, 300),
  "company": (visma_company, 200),
}
WINT: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (wint_sales_invoice, 2000),
  "customer": (wint_customer, 500),
  "account": (account, 300),
  "company": (wint_company, 200),
}


def main() -> None:
  rng = random.Random(20261228)
  with tempfile.TemporaryDirectory() as directory:
    for provider, mappers in (("visma", VISMA), ("wint", WINT)):
      cases = [{"args": [name, make(rng)]} for name, (make, count) in mappers.items() for _ in range(count)]
      inputs = Path(directory) / f"{provider}.json"
      inputs.write_text(json.dumps({"cases": cases}))
      module = "parity:import_export_visma_wint_oracle.ts"
      command = ["node", str(HERE / "run.mjs"), module, provider, str(inputs), "--out", str(OUT / f"{provider}_mapper.expected.json.gz")]
      subprocess.run(command, check=True)


if __name__ == "__main__":
  main()
