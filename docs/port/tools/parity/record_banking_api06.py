"""Re-record banking.api.06's parity fixtures from Accounted (PLAN §6.2; the betalfil is a byte-exact output, §4.6).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_api06.py

Covers src/lib/payments: generateSupplierPain001 (all three payee types, OCR vs Ustrd, several date and debtor-form
groups, with and without a debtor bankgiro and towns, accented / decomposed / astral / '&' text, float amounts that
round on the half öre, over-long message ids), payeeFingerprint, formatPayeeLabel and buildSwishQrPayload; and
src/lib/feed-sync/cursor-window.ts' resolveWindowStartMs and parseBackfillFrom. Seeded: a re-record against the same
Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
SEED = 20261120

NAMES = [
  "Derome Bygg & Industri AB",
  "Demokafé & Crème AB",
  "Café Ångby",
  "Glass 🍦 AB",
  "Åängö Öst <Leverans> \"AB\"",
  "Müller Straße GmbH",
  "Señor Ñandú; Kød ApS",
  "Zoë's Ölbryggeri",
  "  Mellanslag AB  ",
  "Tab\tNy\nrad",
]
CITIES = [None, "", "  ", "Veddige", "Göteborg", "Malmö ", "São Paulo", "Köln & Co"]
AMOUNTS = [737.5, 100, 0.014, 1.005, 2.675, 0.1 + 0.2, 199.291, 1234567.895, 10.075, 99.995, 0.01, 50000]
DATES = ["2026-08-15", "2026-08-20", "2026-09-01", "2026-08-15T00:00:00Z"]
REFERENCES = [
  {"type": "ocr", "value": "12345678"},
  {"type": "ocr", "value": "1234567897"},
  {"type": "invoice_number", "value": "CD3014794407"},
  {"type": "invoice_number", "value": "F-12345678901234567890123456789"},
  {"type": "invoice_number", "value": "Faktura & <nr> é 🍦"},
]
PAYEES = [
  {"type": "bankgiro", "bankgiro": "50501055"},
  {"type": "bankgiro", "bankgiro": "9912346"},
  {"type": "plusgiro", "plusgiro": "1234567"},
  {"type": "plusgiro", "plusgiro": "45674"},
]
BANK_ACCOUNT_PAYEES = [
  {"type": "bank_account", "clearing": "83279", "account": "123456789"},
  {"type": "bank_account", "clearing": "3300", "account": "000123456"},
  {"type": "bank_account", "clearing": "1708", "account": "17082042825"},
]
DEBTORS = [
  {"name": "Testbolaget AB", "orgNumber": "556677-8899", "iban": "SE3550000000054910000003", "bic": "ESSESESS"},
  {"name": "Åkeri & Söner AB", "orgNumber": "5566778899", "iban": "SE3550000000054910000003", "bic": "ESSESESS", "bankgiro": "991-2346"},
  {"name": "Bolaget", "orgNumber": "16556677-8899", "iban": "SE45", "bic": "SWEDSESS", "bankgiro": None, "city": "Stockholm"},
  {"name": "Bolaget", "orgNumber": "556677-8899", "iban": "SE45", "bic": "SWEDSESS", "bankgiro": "", "city": "  Lund  "},
  {"name": "Ingen org", "orgNumber": "--", "iban": "SE45", "bic": "SWEDSESS"},
]
MESSAGE_IDS = ["ACCOUNTED-5566778899-B1A2B3C4D", "X" * 60, "FORTKNOX-5566778899-BB0000000", "M&<>"]
CREATED = ["2026-08-10T12:34:56.789Z", "2026-08-10T12:00:00Z", "2026-03-29T01:30:00.999+02:00", "2026-12-31T23:59:59.999Z"]


def _payment(rng: random.Random, with_bank_account: bool) -> dict[str, object]:
  payees = PAYEES + (BANK_ACCOUNT_PAYEES if with_bank_account else [])
  payment: dict[str, object] = {
    "payee": rng.choice(payees),
    "payeeName": rng.choice(NAMES),
    "amount": rng.choice(AMOUNTS),
    "paymentDate": rng.choice(DATES),
    "reference": rng.choice(REFERENCES),
  }
  city = rng.choice(CITIES)
  if city is not None or rng.random() < 0.5:
    payment["payeeCity"] = city
  return payment


def _pain001_cases(rng: random.Random, with_bank_account: bool) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(250):
    payments = [_payment(rng, with_bank_account) for _ in range(rng.randrange(1, 6))]
    debtor = rng.choice(DEBTORS)
    cases.append([debtor, payments, {"messageId": rng.choice(MESSAGE_IDS), "createdAt": rng.choice(CREATED)}])
  cases.append([DEBTORS[0], [], {"messageId": MESSAGE_IDS[0], "createdAt": CREATED[0]}])
  return cases


def _fingerprint_cases() -> list[list[object]]:
  return [[p] for p in PAYEES + BANK_ACCOUNT_PAYEES + [{"type": "bankgiro", "bankgiro": ""}, {"type": "bank_account", "clearing": "", "account": ""}]]


def _label_cases() -> list[list[object]]:
  return [
    [p]
    for p in PAYEES
    + BANK_ACCOUNT_PAYEES
    + [{"type": "bankgiro", "bankgiro": "123"}, {"type": "plusgiro", "plusgiro": "7"}, {"type": "bankgiro", "bankgiro": ""}]
  ]


def _swish_cases(rng: random.Random) -> list[list[object]]:
  numbers = ["1234567890", "123 456 78 90", "070-123 45 67", "0123456789", "", None, "12345", "123٤٥٦٧٨٩٠", "1230000000 "]
  amounts = [1250, 99.5, 0, -5, 1.005, 0.004, 0.005, 1234.5, 0.1 + 0.2, 10.075]
  messages = ["Faktura 100", " a;b ", "", "x" * 80, "Å;ä;ö  ", "🍦" * 30]
  return [[rng.choice(numbers), rng.choice(amounts), rng.choice(messages)] for _ in range(200)]


def _window_cases() -> list[list[object]]:
  stamps = [
    None,
    "",
    "garbage",
    "2026-09-09T10:00:00.000Z",
    "2026-09-09T09:59:00.000Z",
    "2026-09-20T10:00:00.000Z",
    "2026-01-01",
    "2026-09-09T18:00:00+02:00",
    "1969-12-31T00:00:00Z",
  ]
  now = 1789000000000
  cases: list[list[object]] = []
  for cursor in stamps:
    for connected in stamps[:5]:
      for created in stamps[3:6]:
        for overlap in (0, 86_400_000):
          cases.append([{"cursor": cursor, "connectedAt": connected, "createdAt": created}, overlap, now])
  return cases


def _backfill_cases() -> list[list[object]]:
  values: list[object] = [
    "2026-01-01",
    "2026-02-31",
    "2026-02-29",
    "2024-02-29",
    "2026-13-01",
    "2026-00-10",
    "2026-1-1",
    20260101,
    None,
    "2026-09-15",
    "2026-09-14",
    "2023-09-14",
    "2023-09-13",
    "2023-03-01",
    "2023-02-28",
    "0000-01-01",
    "2026-09-14T00:00:00Z",
    "２０２６-01-01",
  ]
  nows = [{"$date": "2026-09-14T12:00:00.000Z"}, {"$date": "2028-02-29T12:00:00.000Z"}, {"$date": "2026-03-01T00:00:00.000Z"}]
  return [[v, years, now] for v in values for years in (3, 5, 0) for now in nows]


def _record(module: str, export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  pain = "src/lib/payments/pain001-supplier.ts"
  _record(pain, "generateSupplierPain001", _pain001_cases(rng, False), "supplier_pain001.expected.json.gz")
  _record(pain, "generateSupplierPain001", _pain001_cases(rng, True), "supplier_pain001_bank_account.expected.json.gz")
  _record("src/lib/payments/batch-service.ts", "payeeFingerprint", _fingerprint_cases(), "payee_fingerprint.expected.json.gz")
  _record("src/lib/payments/supplier-payee.ts", "formatPayeeLabel", _label_cases(), "format_payee_label.expected.json.gz")
  _record("src/lib/payments/swish.ts", "buildSwishQrPayload", _swish_cases(rng), "swish_qr_payload.expected.json.gz")
  cursor = "src/lib/feed-sync/cursor-window.ts"
  _record(cursor, "resolveWindowStartMs", _window_cases(), "resolve_window_start_ms.expected.json.gz")
  _record(cursor, "parseBackfillFrom", _backfill_cases(), "parse_backfill_from.expected.json.gz")


if __name__ == "__main__":
  main()
