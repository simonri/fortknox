"""Record the Björn Lundén mappers' parity fixture from Accounted (PLAN 6.2; import_export.api.13).

  docs/port/tools/parity/setup.sh                                                # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_bjornlunden_mapper.py  # writes import_export/bjornlunden_mapper.expected.json.gz

| Fixture (under import_export/) | TS (import_export_bjornlunden_mapper_oracle.ts) | Python             |
| ------------------------------ | ----------------------------------------------- | ------------------ |
| bjornlunden_mapper             | src/lib/providers/bjornlunden/mapper.ts         | bjornlunden_mapper |

Deterministic: a re-record against the same Accounted commit reproduces the file byte for byte.
"""

import json
import random
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/import_export/bjornlunden_mapper.expected.json.gz"
AMOUNTS = [0, 1250, 1250.5, 0.1, 0.3, 1999.99, -1250, -0.1, 333.33, 1e21, None]
STATUSES = [[], [0], [1], [2], [3], [4], [5], [6], [7], [8], [40, 1], [3, 41], ["2"], [None], ["x", 5], "Cancelled", "SENT", "credited", "other", 2, None]
TEXTS = ["Kund AB", "", None, "Å"]
IDS = [1, "1000", "", 0, None, 5.5]
TERMS = ["30", 30, "", "x", None, 10.5, " 14 "]
ORG = ["5560551234", "", None]

type Raw = dict[str, object]


def fields(rng: random.Random, **choices: list[object]) -> Raw:
  """Each key absent once in five, so undefined and null are both met."""
  return {key: rng.choice(values) for key, values in choices.items() if rng.random() < 0.8}


def invoice(rng: random.Random) -> Raw:
  raw = fields(rng, entityId=IDS, invoiceNumber=IDS, invoiceDate=["2026-02-11", None], dueDate=["2026-03-13", None], currency=["SEK", "EUR", None])
  raw |= fields(
    rng, customerId=IDS, customerName=TEXTS, supplierId=IDS, supplierName=TEXTS, paid=[True, False, False, "true"], preliminary=[True, False, False]
  )
  raw |= fields(rng, amount=AMOUNTS, amountInLocalCurrency=AMOUNTS, amountPaidInLocalCurrency=AMOUNTS, amountRemainingInLocalCurrency=AMOUNTS, status=STATUSES)
  if rng.random() < 0.3:
    raw[rng.choice(["vatAmountInLocalCurrency", "vatAmount", "vat", "totalVat"])] = rng.choice([250, "250.10", 0, "", None, "x", 0.1])
  return raw


def register(rng: random.Random) -> Raw:
  raw = fields(rng, entityId=IDS, id=IDS, name=TEXTS, organisationNumber=ORG, organisationId=ORG, vatNumber=TEXTS, vatNr=TEXTS, paymentTerms=TERMS)
  raw |= fields(rng, closed=[True, False, None], phone=TEXTS, email=TEXTS, bg=TEXTS, pg=TEXTS, iban=TEXTS)
  keys = ("street", "box", "zip", "city", "country", "address1", "address2", "zipCode", "countryCode")
  return raw | fields(rng, **dict.fromkeys(keys, TEXTS))


def journal(rng: random.Random) -> Raw:
  raw = fields(rng, entityId=IDS, journalId=["B", None], journalEntryId=IDS, journalEntryDate=["2025-01-08", None], journalEntryText=TEXTS)
  raw |= fields(rng, financialYearId=[9, "9", None], totalDebitSum=AMOUNTS, totalCreditSum=AMOUNTS)
  entries = [fields(rng, accountId=["1930", 1930, None], amount=AMOUNTS, text=TEXTS) for _ in range(rng.randrange(5))]
  return raw | rng.choice([{}, {"ledgerEntries": None}, *[{"ledgerEntries": entries}] * 6])


def account(rng: random.Random) -> Raw:
  number = rng.choice([1000, 1999, 2000, 2999, 3000, 3999, 4000, 8999, 9000, 99])
  raw = fields(rng, id=[number, str(number), f"0{number}", "x", None], name=TEXTS, type=["asset", "LIABILITY", "income", "cost", "other", "", None])
  return raw | fields(rng, vatCode=["0", 5, None], sruCode=["7281", 7281, None], closed=[True, False], debit=[*AMOUNTS, "10.5"], credit=AMOUNTS)


def company(rng: random.Random) -> Raw:
  raw = fields(rng, name=TEXTS, orgNumber=ORG, street=TEXTS, box=TEXTS, zip=TEXTS, city=TEXTS, country=TEXTS, phone=TEXTS, email=TEXTS, vatNumber=TEXTS)
  return raw | fields(rng, preferredSettings=[{"currency": "SEK"}, {"currency": "EUR"}, {"currency": None}, {}, None, "EUR", 5, [{"currency": "EUR"}]])


CASES: dict[str, tuple[Callable[[random.Random], Raw], int]] = {
  "salesInvoice": (invoice, 1500),
  "supplierInvoice": (invoice, 1500),
  "customer": (register, 400),
  "supplier": (register, 400),
  "journal": (journal, 500),
  "account": (account, 500),
  "company": (company, 200),
}


def main() -> None:
  rng = random.Random(20261228)
  cases = [[name, make(rng)] for name, (make, count) in CASES.items() for _ in range(count)]
  with tempfile.TemporaryDirectory() as directory:
    inputs = Path(directory) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    module = "parity:import_export_bjornlunden_mapper_oracle.ts"
    subprocess.run(["node", str(HERE / "run.mjs"), module, "bjornlunden", str(inputs), "--out", str(OUT)], check=True)


if __name__ == "__main__":
  main()
