"""Re-record the purchasing.api.07 parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_purchasing_api07.py         # writes the *.expected.json.gz files

lib/bankgiro/domestic-account.ts: normalizeBankNumber, isValidClearing, isPayableAccountFor and
resolveDomesticBankAccount over seeded clearing/account pairs: 3 to 6 digit clearings, accounts of 0 to 13 digits, the
11-digit form that repeats the clearing, and noise (hyphens, JS and non-JS whitespace, letters, non-ASCII digits).

lib/operations/supplier-invoice-attest.ts (through purchasing_api07_oracle.ts): AttestPolicyInput and
AttestSubstituteInput over good bodies with up to three fields replaced or dropped.

lib/expenses/expense-claim-vat.ts: expenseClaimReverseChargeLines over cost accounts, momskoder and amounts, and
vatCaseFromReceipt over currencies, VAT amounts and VAT numbers (no address: lib/vat/seller-country.ts is vat's).

lib/categories/purchase-category-search.ts: foldSearchText, and searchPurchaseCategories over the sv and en messages (through
the oracle), over words and word parts of the names, noise and pairs of them.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/purchasing"
MODULE = "src/lib/bankgiro/domestic-account.ts"
ORACLE = "parity:purchasing_api07_oracle.ts"
EXPENSE_VAT = "src/lib/expenses/expense-claim-vat.ts"
CATEGORY_SEARCH = "src/lib/categories/purchase-category-search.ts"
SEED = 20261224

_NOISE = ["-", " ", "\t", "\n", "\u00a0", "\ufeff", "\u2009", "\u0085", "\u001f", "a", "\u0663", "\uff11", "."]


def _digits(rng: random.Random, length: int) -> str:
  return "".join(rng.choice("0123456789") for _ in range(length))


def _noisy(rng: random.Random, value: str) -> str:
  chars = list(value)
  for _ in range(rng.choice([0, 0, 0, 1, 2])):
    chars.insert(rng.randint(0, len(chars)), rng.choice(_NOISE))
  return "".join(chars)


def pairs(rng: random.Random) -> list[list[str | None]]:
  out: list[list[str | None]] = [
    [None, None],
    ["", ""],
    ["8327-9", "1234 5678"],
    ["3300", "33001234567"],
    ["3300", "33011234567"],
    ["83279", "83271234567"],
    ["9420", "4172385\n"],
    ["9420\n", "4172385"],
    ["6000", None],
    [None, "1234567"],
  ]
  for _ in range(3000):
    clearing = rng.choice(["8", "", "", ""]) + _digits(rng, rng.choice([3, 4, 4, 4, 5]))
    account = _digits(rng, rng.randint(0, 13))
    if rng.random() < 0.2:
      account = clearing[:4] + _digits(rng, 7)
    out.append([_noisy(rng, clearing), _noisy(rng, account)])
  return out


ANNA, BO = "0b8f3e9a-2b1c-4c47-9a39-3a0f6f4f1d11", "6D2A1C3E-8f4b-4a5d-9e7f-1a2b3c4d5e6f"
_AMOUNTS = [None, 0, 0.001, 0.01, -1, 5000, 1e12, 999999999999, 999999999999.5, 1e13, "5000", True]
_PEOPLE = [[], [ANNA], [ANNA, BO, ANNA], ["anna"], [None], None, ANNA, [ANNA] * 200, [ANNA] * 201]
_POLICY: dict[str, list[Any]] = {
  "enabled": [True, False, None, "true", 1],
  "threshold_amount": _AMOUNTS,
  "mode": ["any", "all", "some", None],
  "attesters": _PEOPLE,
  "preparer_may_attest": [True, False, None, "no"],
  "two_step_from_sek": _AMOUNTS,
  "limits": [[], None, "x", *([{"user_id": ANNA, "max_amount_sek": a}] for a in _AMOUNTS), [{"user_id": "anna", "max_amount_sek": 5}], [{"user_id": BO}], [7]],
  "pre_attesters": _PEOPLE,
  "project_attesters": [
    [],
    None,
    *([{"project": p, "attesters": [ANNA]}] for p in ["P1", " P1 ", "", "  ", "x" * 40, "x" * 41, 'a"b', "{a}", 7, None]),
    *([{"project": "P1", "attesters": a}] for a in _PEOPLE),
  ],
  "unknown": [1],
}
_DAYS = ["2026-12-21", "2027-01-06", "2026-12-01", "2027-12-21", "2027-12-22", "2028-01-06", "21/12", "2026-02-30", "0001-01-01", None, 7]
_SUBSTITUTE: dict[str, list[Any]] = {
  "user_id": [ANNA, BO, "anna", None],
  "substitute_user_id": [ANNA, BO, "bo", None],
  "starts_on": _DAYS,
  "ends_on": _DAYS,
}


def bodies(rng: random.Random, good: dict[str, Any], values: dict[str, list[Any]], count: int) -> list[Any]:
  out: list[Any] = [good, {}, None, [], "x", 7, *({**good, key: value} for key, options in values.items() for value in options)]
  for _ in range(count):
    body = dict(good)
    for key in rng.sample(list(values), rng.randint(1, 3)):
      if rng.random() < 0.15:
        body.pop(key, None)
      else:
        body[key] = rng.choice(values[key])
    out.append(body)
  return out


_ACCOUNTS = ["6540", "5420", "7610", "8410", "4010", "4425", "4512", "4515", "4516", "4531", "4532", "4533", "4535", "4536", "4537", "4545", "4598", "6541"]
_TREATMENTS = [
  None,
  "standard_25",
  "reduced_12",
  "exempt",
  "reverse_charge",
  "reverse_charge_domestic",
  "reverse_charge_eu_goods",
  "reverse_charge_eu_services",
  "reverse_charge_non_eu_services",
  "import_goods",
  "triangulation_eu_goods",
]


def reverse_charge_cases(rng: random.Random) -> list[list[Any]]:
  out: list[list[Any]] = []
  for account in _ACCOUNTS:
    for kind in ("eu_services", "non_eu_services"):
      out.append([rng.choice([1000, 262.5, 0.01, 0.02]), kind, account, None])
      for treatment in _TREATMENTS:
        row = {"default_vat_treatment": treatment, "default_vat_rate": rng.choice([None, 0, 0.06, 0.12, 0.25])}
        out.append([rng.randint(1, 5_000_000) / 100, kind, account, row])
  return out


_VAT_NUMBERS = [None, "", "SE556677889901", "se 5566778899 01", "DE123456789", "ie 638 8047 v", "EU372000041", "12-3456789", "S-E1", "S", "ÅÄ123", "s\u00a0e1"]


def receipts() -> list[list[Any]]:
  return [
    [{"currency": currency, "vatAmount": amount, "sellerVatNumber": number}]
    for currency in ("SEK", "sek", "EUR", "usd", "")
    for amount in (None, 0, -5, 0.01, 125)
    for number in _VAT_NUMBERS
  ]


def queries(rng: random.Random) -> list[str]:
  messages = Path.home() / ".cache/fortknox/accounted-parity/src/messages"
  words: list[str] = ["server", "stol", "chair", "tåg", "TAG", "café", "it-support", "zzzz", "ord", "tax"]

  def collect(node: Any) -> None:
    if isinstance(node, dict):
      for value in node.values():
        collect(value)
    elif isinstance(node, str):
      words.extend(node.split())

  for locale in ("sv", "en"):
    collect(json.loads((messages / f"{locale}.json").read_text())["purchaseCategories"])
  words = sorted(set(words))
  out = ["", "   ", " , ", "\u0130stanbul", "e\u0301l", "\ufb01lm", "x\u200by", "\u00bd", "\u2167", "\u1e9e\u00df", "\u039f\u03a3 a"]
  for _ in range(500):
    word = rng.choice(words)
    start = rng.randint(0, max(0, len(word) - 2))
    part = word[start : start + rng.randint(1, 6)] if rng.random() < 0.5 else word
    out.append(part if rng.random() < 0.7 else part + rng.choice([" ", ",", " & ", "-"]) + rng.choice(words)[: rng.randint(1, 8)])
  return out


def record(export: str, cases: list[list[Any]], name: str, module: str = MODULE) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f)
  # The operation's file loads the attest service, which is behind `server-only`: the react-server condition, as Next.js.
  conditions = ["--conditions", "react-server"] if module == ORACLE else []
  subprocess.run(["node", str(RUN), module, export, f.name, *conditions, "--out", str(OUT / f"{name}.expected.json.gz")], check=True)


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  corpus = pairs(random.Random(SEED))
  record("normalizeBankNumber", [[value] for pair in corpus for value in pair], "normalize_bank_number")
  record("isValidClearing", [[pair[0] or ""] for pair in corpus], "is_valid_clearing")
  record("isPayableAccountFor", [[pair[0] or "", pair[1] or ""] for pair in corpus], "is_payable_account_for")
  record("resolveDomesticBankAccount", corpus, "resolve_domestic_bank_account")
  rng = random.Random(SEED)
  policy = {"enabled": True, "threshold_amount": 5000, "mode": "any", "attesters": [ANNA, BO], "preparer_may_attest": False}
  substitute = {"user_id": ANNA, "substitute_user_id": BO, "starts_on": "2026-12-21", "ends_on": "2027-01-06"}
  cases = [["policy", body] for body in bodies(rng, policy, _POLICY, 400)]
  cases += [["substitute", body] for body in bodies(rng, substitute, _SUBSTITUTE, 300)]
  record("parseAttestBody", cases, "parse_attest_body", ORACLE)
  record("expenseClaimReverseChargeLines", reverse_charge_cases(random.Random(SEED)), "expense_claim_reverse_charge_lines", EXPENSE_VAT)
  record("vatCaseFromReceipt", receipts(), "vat_case_from_receipt", EXPENSE_VAT)
  asked = queries(random.Random(SEED))
  record("foldSearchText", [[query] for query in asked], "fold_search_text", CATEGORY_SEARCH)
  record("searchCategories", [[locale, query] for locale in ("sv", "en") for query in asked], "search_purchase_categories", ORACLE)


if __name__ == "__main__":
  main()
