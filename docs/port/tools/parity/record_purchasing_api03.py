"""Re-record the purchasing.api.03 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api03.py         # writes the *.expected.json.gz files

- lib/bankgiro/luhn.ts: luhnCheckDigit over seeded digit strings, and luhnValidate, validateBankgiroNumber,
  formatBankgiroNumber, validatePlusgiroNumber, formatPlusgiroNumber, generateOcrReference, generateLengthDigitOcrReference and
  validateOcrReference
  over a corpus of seeded numbers (valid and off-by-one check digits, every length around the bounds) mixed with
  separators (hyphen, JS whitespace such as U+FEFF and U+00A0, and non-JS whitespace such as U+0085 and U+001F),
  letters and non-ASCII digits.
- lib/bankgiro/account-number.ts: validateSwedishAccountChecksum over every 4-digit clearing and over seeded
  clearing/account pairs around the range edges, with formatting noise, 5-digit clearings and out-of-range lengths;
  hasSwedishAccountChecksumRule over the same clearings.
- lib/documents/inbox-extraction/extract-invoice-fields.ts: promoteSingleProminentAmount, stripOwnCompanyAsSupplier and
  dropMalformedVatNumber over
  seeded readings (document kinds, totals, prominent amount lists; own identities against org, VAT and name variants).

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
SEED = 20261122
LUHN = "src/lib/bankgiro/luhn.ts"
EXTRACT = "src/lib/documents/inbox-extraction/extract-invoice-fields.ts"
ACCOUNT = "src/lib/bankgiro/account-number.ts"

_NOISE = ["-", " ", "\t", " ", "﻿", " ", "\u0085", "\u001f", "a", "٣", "１", "+", "."]


def _luhn(digits: str) -> int:
  total = 0
  for i in range(len(digits) - 1, -1, -1):
    product = int(digits[i]) * (2 if (len(digits) - 1 - i) % 2 == 0 else 1)
    total += product - 9 if product > 9 else product
  return (10 - total % 10) % 10


def _number(rng: random.Random, length: int) -> str:
  body = "".join(rng.choice("0123456789") for _ in range(max(length - 1, 0)))
  check = _luhn(body) if body else rng.randint(0, 9)
  if rng.random() < 0.3:
    check = (check + rng.randint(1, 9)) % 10
  return body + str(check)


def _noisy(rng: random.Random, value: str) -> str:
  chars = list(value)
  for _ in range(rng.choice([0, 0, 1, 1, 2, 3])):
    chars.insert(rng.randint(0, len(chars)), rng.choice(_NOISE))
  return "".join(chars)


def number_corpus(rng: random.Random) -> list[str]:
  corpus = ["", "5", "00", "9912346", "991-2346", "5555-5551", "4567-4", "123455", "ABC", "1" * 25, "1" * 26, "INV-2024-001"]
  for _ in range(3000):
    corpus.append(_noisy(rng, _number(rng, rng.randint(1, 27))))
  return corpus


def check_digit_cases(rng: random.Random) -> list[dict[str, object]]:
  cases: list[dict[str, object]] = [{"args": [""]}, {"args": ["0"]}]
  for _ in range(2000):
    cases.append({"args": ["".join(rng.choice("0123456789") for _ in range(rng.randint(1, 30)))]})
  return cases


_CLEARINGS = [
  1100, 1199, 1200, 1399, 1400, 2099, 2100, 2399, 2400, 2499, 2500, 2999, 3000, 3299, 3300, 3301, 3409, 3410, 3782, 3999,
  4000, 4999, 5000, 5999, 6000, 6999, 7000, 7999, 8000, 8999, 9000, 9399, 9400, 9420, 9449, 9450, 9999,
]


def account_cases(rng: random.Random) -> list[dict[str, list[str | None]]]:
  cases: list[dict[str, list[str | None]]] = [
    {"args": ["9420", "4172385"]},
    {"args": ["9420", "4172386"]},
    {"args": ["", ""]},
    {"args": [None, None]},
    {"args": ["7000", None]},
    {"args": ["12", "1234567"]},
  ]
  for _ in range(4000):
    clearing = str(rng.choice(_CLEARINGS) if rng.random() < 0.6 else rng.randint(1000, 9999))
    if rng.random() < 0.2:
      clearing += str(rng.randint(0, 9))
    if rng.random() < 0.15:
      clearing = clearing[: rng.randint(0, 3)]
    account = "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 12)))
    if rng.random() < 0.5 and len(account) > 1:
      account = account[:-1] + str(_luhn(account[:-1]))
    cases.append({"args": [_noisy(rng, clearing) if rng.random() < 0.2 else clearing, _noisy(rng, account) if rng.random() < 0.2 else account]})
  return cases


def every_clearing_cases() -> list[dict[str, list[str]]]:
  """Each clearing with ten accounts that differ in the last digit only: one passes, so its rule shows."""
  return [{"args": [str(clearing), f"123456{digit}"]} for clearing in range(1000, 10000) for digit in range(10)]


_SUPPLIER_KEYS = ("name", "orgNumber", "vatNumber", "address", "bankgiro", "plusgiro", "iban", "bic")


def _reading(rng: random.Random) -> dict[str, object]:
  reading: dict[str, object] = {
    "documentKind": rng.choice(["other", "government_letter", "receipt", "supplier_invoice", "credit_note", None]),
    "supplier": {k: None for k in _SUPPLIER_KEYS},
    "invoice": {"invoiceNumber": None, "invoiceDate": None, "dueDate": None, "paymentReference": None, "currency": "SEK"},
    "lineItems": [],
    "totals": {"subtotal": None, "vatAmount": None, "total": rng.choice([None, None, 0, 125.5, -40]), "roundingAmount": None},
    "vatBreakdown": [],
    "confidence": 1,
  }
  roll = rng.random()
  if roll < 0.8:
    amounts = []
    for _ in range(rng.randint(0, 4)):
      amounts.append({"amount": rng.choice([0, 2500, 2500, 199.99, -100, 1e-7, 86, 16.4]), "label": rng.choice([None, "Pris", "Belopp"])})
    reading["prominentAmounts"] = amounts
  if rng.random() < 0.1:
    reading["totalSource"] = None
  return reading


def promote_cases(rng: random.Random) -> list[dict[str, object]]:
  return [{"args": [_reading(rng)]} for _ in range(1500)]


_OWN = [
  {"orgNumber": "556677-8899", "name": "Testbrand AB"},
  {"orgNumber": "195505055566", "name": "Firma X Enskild"},
  {"orgNumber": None, "name": None},
  {"orgNumber": "", "name": ""},
  {"orgNumber": "junk", "name": "  Testbrand AB  "},
  {"orgNumber": "5566778899", "name": None, "companyId": "c-1"},
]
_ORG_VARIANTS = ["5566778899", "556677-8899", "165566778899", "16556677-8899", "5029032081", "550505-5566", "195505055566", "abc", None, ""]
_VAT_VARIANTS = ["SE556677889901", "556677889901", "SE 556677-8899 01", "SE502903208101", "SE550505556601", "DE123456789", None, ""]
_NAMES = ["Testbrand AB", "  testbrand ab ", "TESTBRAND AB", "Något AB", "Firma X Enskild", "SEB", None, ""]


def strip_cases(rng: random.Random) -> list[dict[str, object]]:
  cases: list[dict[str, object]] = []
  for _ in range(1500):
    reading = _reading(rng)
    supplier = {k: None for k in _SUPPLIER_KEYS}
    supplier.update(
      {"name": rng.choice(_NAMES), "orgNumber": rng.choice(_ORG_VARIANTS), "vatNumber": rng.choice(_VAT_VARIANTS), "address": rng.choice([None, "Gatan 1"])}
    )
    reading["supplier"] = supplier
    own = rng.choice([*_OWN, None])
    cases.append({"args": [reading] if own is None else [reading, own]})
  return cases


_VAT_LABELS = ["SESL000D", "SE5566778899", "SESE556677889901", "GB123456789", "IE3668997OH", "EL123456789", "GR123456789", "XI123456789", "DE12"]


def vat_cases(strips: list[dict[str, object]]) -> list[dict[str, object]]:
  cases: list[dict[str, object]] = [{"args": [case["args"][0]]} for case in strips[:300]]  # type: ignore[index]
  base = cases[0]["args"][0]  # type: ignore[index]
  return [*cases, *({"args": [{**base, "supplier": {**base["supplier"], "vatNumber": v}}]} for v in _VAT_LABELS)]


def record(module: str, export: str, cases: list[dict[str, object]], name: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(SEED)
  record(LUHN, "luhnCheckDigit", check_digit_cases(rng), "luhn_check_digit")
  corpus = [{"args": [n]} for n in number_corpus(rng)]
  for export, name in (
    ("luhnValidate", "luhn_validate"),
    ("validateBankgiroNumber", "validate_bankgiro_number"),
    ("formatBankgiroNumber", "format_bankgiro_number"),
    ("validatePlusgiroNumber", "validate_plusgiro_number"),
    ("formatPlusgiroNumber", "format_plusgiro_number"),
    ("generateOcrReference", "generate_ocr_reference"),
    ("generateLengthDigitOcrReference", "generate_length_digit_ocr_reference"),
    ("validateOcrReference", "validate_ocr_reference"),
  ):
    record(LUHN, export, corpus, name)
  accounts = [*account_cases(rng), *every_clearing_cases()]
  record(ACCOUNT, "validateSwedishAccountChecksum", accounts, "validate_swedish_account_checksum")
  record(ACCOUNT, "hasSwedishAccountChecksumRule", [{"args": case["args"][:1]} for case in accounts], "has_swedish_account_checksum_rule")
  record(EXTRACT, "promoteSingleProminentAmount", promote_cases(rng), "promote_single_prominent_amount")
  strips = strip_cases(rng)
  record(EXTRACT, "stripOwnCompanyAsSupplier", strips, "strip_own_company_as_supplier")
  record(EXTRACT, "dropMalformedVatNumber", vat_cases(strips), "drop_malformed_vat_number")


if __name__ == "__main__":
  sys.exit(main())
