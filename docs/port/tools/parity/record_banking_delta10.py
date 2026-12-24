"""Record banking.delta.10's parity fixtures from Accounted at the pin (PLAN §6.2; both files are byte-exact outputs, §4.6).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_delta10.py

Covers what record_banking_api06.py's debtors do not reach: generateSupplierPain001 for the banks with a form of their own
(Danske Bank, Nordea with and without its ids, Swedbank ISO 2.0) over every payee type, and generateSupplierBgLb. The
payments, names and references are record_banking_api06.py's. Seeded: a re-record of the same commit is byte-identical.
"""

import random

from record_banking_api06 import AMOUNTS, CREATED, MESSAGE_IDS, NAMES, _payment, _record

SEED = 20261223

BASE = {"name": "Kalle's Åkeri & Söner AB", "orgNumber": "556677-8899", "iban": "SE3550000000054910000003", "bankgiro": "991-2346"}
SWEDBANK = {"signerId": "260637712ORI0003", "corporatePayId": "260637712CPO0001"}
DEBTORS = [
  {**BASE, "bic": "DABASESX"},
  {**BASE, "bic": " dabasesxxxx", "city": "Malmö"},
  {**BASE, "bic": "NDEASESS"},
  {**BASE, "bic": "NDEASESS", "nordeaSignerId": "NB10000123456", "city": "Uppsala"},
  {**BASE, "bic": "ndeasessxxx", "nordeaSignerId": "NB10000123456", "nordeaAgreementId": "NB123456"},
  {**BASE, "bic": "NDEASESS", "nordeaSignerId": "NB10000123456", "nordeaAgreementId": "NB123456", "city": " Lund "},
  {**BASE, "bic": "SWEDSESS", "swedbank": SWEDBANK},
  {**BASE, "bic": "swedsessxxx", "swedbank": SWEDBANK, "city": "Göteborg"},
  {**BASE, "bic": "SWEDSESS", "swedbank": None, "nordeaSignerId": None, "nordeaAgreementId": None},
  {**BASE, "bic": "HANDSESS", "city": "Côte d'Azur"},
]
MORE_ACCOUNTS = [
  {"type": "bank_account", "clearing": "8327", "account": "12345678"},
  {"type": "bank_account", "clearing": "8901-1", "account": "914 616 842-3"},
  {"type": "bank_account", "clearing": "6000", "account": "123456789"},
  {"type": "bank_account", "clearing": "1344", "account": "2045678"},
  # Refused by name: no file can carry them.
  {"type": "bank_account", "clearing": "12", "account": "1"},
]
SENDERS = ["991-2346", "5050-1055", "50501055", " 991 2346 ", "12", "", "123456789"]
GIROS = [
  {"type": "bankgiro", "bankgiro": "50501055"},
  {"type": "bankgiro", "bankgiro": "991-2346"},
  {"type": "plusgiro", "plusgiro": "123456-6"},
  {"type": "plusgiro", "plusgiro": "45674"},
]
LB_REFERENCES = ["12345678", "F-2026-118", "Faktura & é 🍦 “x”", "F-12345678901234567890123456789", "", "Tab\tNy\r\nrad"]
DAYS = ["2026-08-15", "2026-12-31", "2027-01-04"]


def _pain001_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for index in range(400):
    payments = [_payment(rng, True) for _ in range(rng.randrange(1, 6))]
    if rng.random() < 0.5:
      # The unpayable account only now and then: it refuses the whole file.
      payments[0]["payee"] = rng.choice(MORE_ACCOUNTS if rng.random() < 0.2 else MORE_ACCOUNTS[:-1])
    cases.append([DEBTORS[index % len(DEBTORS)], payments, {"messageId": rng.choice(MESSAGE_IDS), "createdAt": rng.choice(CREATED)}])
  return cases


def _lb_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = [["991-2346", [], {"writeDate": DAYS[0]}]]
  for _ in range(300):
    payments = [
      {
        "payee": rng.choice(GIROS),
        "reference": rng.choice(LB_REFERENCES),
        # 0.004 rounds to nothing and is refused; kept rare.
        "amount": 0.004 if rng.random() < 0.03 else rng.choice(AMOUNTS),
        "paymentDate": rng.choice(DAYS),
        "payeeName": rng.choice(NAMES),
      }
      for _ in range(rng.randrange(1, 6))
    ]
    sender = rng.choice(SENDERS) if rng.random() < 0.2 else SENDERS[0]
    cases.append([sender, payments, {"writeDate": rng.choice([*DAYS, "2026-1-1"] if rng.random() < 0.1 else DAYS)}])
  return cases


def main() -> None:
  rng = random.Random(SEED)
  _record("src/lib/payments/pain001-supplier.ts", "generateSupplierPain001", _pain001_cases(rng), "supplier_pain001_banks.expected.json.gz")
  _record("src/lib/payments/bg-lb.ts", "generateSupplierBgLb", _lb_cases(rng), "supplier_bg_lb.expected.json.gz")


if __name__ == "__main__":
  main()
