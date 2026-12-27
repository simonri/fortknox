"""Re-record invoicing.api.15's collections parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_invoicing_collections.py        # writes the collections_*.expected.json.gz files

Covers, through connect_collections_oracle.ts:
- the collections family of packages/connect-contract: the operation table, the package's own fixtures, and what every
  operation's request and response schema answers (parsed value or issues) for its fixture with one value replaced at a time
  by a grid of wrong types, bounds and formats, one key dropped, an unknown key added, and the refinements' cases;
- lib/collections/activation-form.ts: the five body schemas over the same grid, the step validators, the booking accounts and
  the payout choices;
- lib/collections/adapters/fake.ts: whole cases walked through actions, payments, reverts and credit notes, over seeded walks;
- the settlement samples of lib/collections/__tests__/settlement-samples.ts.
The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import copy
import gzip
import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
ORACLE = "parity:connect_collections_oracle.ts"
SEED = 20261225

STRINGS = [
  "", " ", " x ", "2026-02-29", "2024-02-29", "2026-10-04", "2026-10-04\n", "2026-10-04T08:00:00Z", "2026-10-04T08:00:00+02:00",
  "2026-10-04T08:00Z", "2026-10-04T08:00:00.123Z", "SE", "se", "SEK", "NOK", "5560125790", "556012-5790", "195001182046", "a@b.se", "a b@c.se",
  "https://a.example.com/x", " https://a.example.com/x\t", "http://a.example.com", "https://127.0.0.1/x", "https://localhost/x", "javascript:alert(1)",
  "https:/a.example.com", "HTTPS://A.Example.com", "QUJD", "QUJ", "QUI=", "QU J", "0" * 64, "A" * 64, "x" * 64, "x" * 65, "x" * 129, "å" * 301, "\U0001f600" * 33,
  "123", "1" * 21, "paid", "start", "withdraw", "reminder", "staged", "bankgiro", "33333333-3333-4333-8333-333333333333", "111 22", "1689", "19300",
]  # fmt: skip
NUMBERS = [0, -1, 1, 0.5, 100, 100.55, 100.555, 0.1 + 0.2, 1e21, 1e-7, 101, 501, 1000.01]
OTHERS: list[Any] = [None, True, False, [], {}, ["x"], [None]]
REPLACEMENTS: list[Any] = [*STRINGS, *NUMBERS, *OTHERS]

FORMS: dict[str, dict[str, Any]] = {
  "consent": {"termsVersion": "2026-10", "dpaVersion": None, "acceptTerms": True, "acceptDataSharing": True},
  "terms": {"termsVersion": "2026-10", "accept": True},
  "signature": {"sendToSigner": True, "signerEmail": "vd@test.se", "language": "en"},
  "settings": {
    "minimumAmount": 100,
    "defaultStartStep": "reminder",
    "reminderFeeTermsSince": "2026-01-01",
    "lateInterest": {"percent": 12, "agreedSince": "2026-01-01"},
    "distributionEnabled": False,
    "clearingAccount": "1689",
    "payoutAccount": "1930",
    "autoBookCollectedPayments": True,
    "autoBookSettlements": True,
    "ladderMode": "staged",
    "ladderDaysAfterDue": 10,
  },
  "onboarding": {
    "company": {
      "name": "Test AB",
      "addressLine1": "Storgatan 1",
      "addressLine2": None,
      "postalCode": "111 22",
      "city": "Stockholm",
      "email": "a@b.se",
      "phone": None,
      "vatRegistered": False,
      "vatNumber": None,
      "payout": {"cashAccountId": "33333333-3333-4333-8333-333333333333", "kind": "bankgiro"},
    },
    "kyc": {
      "businessDescription": "Bygg",
      "invoicesAbroad": True,
      "invoicesAbroadDescription": "Norge",
      "pep": False,
      "pepDescription": None,
      "sanctions": False,
      "sanctionsDescription": None,
    },
    "rules": {
      "minimumAmount": 1,
      "defaultStartStep": "reminder",
      "reminderFeeTermsSince": None,
      "lateInterest": {"percent": 12, "agreedSince": "2026-01-01"},
      "ladderMode": "off",
    },
  },
}


def _paths(value: Any, at: tuple[str | int, ...] = ()) -> list[tuple[str | int, ...]]:
  """Every key of the body, into the first item of each list and never into the free-form `raw`."""
  out = [at] if at else []
  if isinstance(value, dict):
    for key, item in value.items():
      out += [(*at, key)] if key == "raw" else _paths(item, (*at, key))
  elif isinstance(value, list) and value:
    out += _paths(value[0], (*at, 0))
  return out


def with_value(body: Any, path: tuple[str | int, ...], change: Any, *, drop: bool = False) -> Any:
  changed = copy.deepcopy(body)
  target = changed
  for key in path[:-1]:
    target = target[key]
  if drop:
    del target[path[-1]]
  else:
    target[path[-1]] = change
  return changed


def grid(rng: random.Random, body: Any, per_path: int) -> list[Any]:
  cases = [body, None, [], "x"]
  if isinstance(body, dict):
    cases += [{}, {**body, "unknownKey": 1}]
  for path in _paths(body):
    cases.append(with_value(body, path, None, drop=True))
    cases += [with_value(body, path, value) for value in (None, "", *rng.sample(REPLACEMENTS, per_path))]
  return cases


def _open_case_refinements(body: dict[str, Any]) -> list[Any]:
  interest = {"annualPercent": 12, "fromDate": body["invoice"]["dueDate"], "agreedSince": "2020-01-01"}
  cases = []
  for changes in (
    {"invoice.dueDate": "2000-01-01"},
    {"invoice.claimVatAmount": 999999},
    {"invoice.claimRemaining": 999999},
    {"debtor.kind": "business", "debtor.orgNumber": None},
    {"debtor.kind": "business", "debtor.orgNumber": None, "debtor.address.countryCode": "NO"},
    {"debtor.kind": "private", "debtor.orgNumber": None, "lateInterest": interest},
    {"lateInterest": interest},
    {"lateInterest": {**interest, "agreedSince": "2099-01-01", "fromDate": "2000-01-01"}},
    {"lateInterest": {**interest, "annualPercent": 101}},
    {"invoice.dueDate": "2000-01-01", "invoice.claimRemaining": 999999, "debtor.orgNumber": None, "debtor.kind": "private", "lateInterest": interest},
  ):
    case = body
    for path, value in changes.items():
      case = with_value(case, tuple(path.split(".")), value)
    cases.append(case)
  return cases


def _contract_cases(rng: random.Random, fixtures: dict[str, Any]) -> list[list[Any]]:
  cases = [[op, side, body] for op, both in fixtures.items() for side in ("request", "response") for body in grid(rng, both[side], 6)]
  cases += [["openCase", "request", body] for body in _open_case_refinements(fixtures["openCase"]["request"])]
  kyc = ("invoicesAbroad", "pep", "sanctions")
  onboard = fixtures["onboard"]["request"]
  for flags in range(8):
    body = copy.deepcopy(onboard)
    for i, flag in enumerate(kyc):
      body["kyc"] |= {flag: bool(flags >> i & 1), f"{flag}Description": rng.choice((None, "", " ", "Ja"))}
    body["creditor"] |= {"kind": rng.choice(("company", "sole_trader")), "personalNumber": rng.choice((None, "195001182046"))}
    cases.append(["onboard", "request", body])
  for action in ("start", "pause", "approve_step"):
    for step in (None, "reminder", "collection"):
      cases.append(["caseAction", "request", {**fixtures["caseAction"]["request"], "action": action, "step": step}])
  return cases


def _form_cases(rng: random.Random) -> list[list[Any]]:
  cases = [[name, body] for name, form in FORMS.items() for body in grid(rng, form, 14)]
  cases += [["settings", {key: value}] for key, value in FORMS["settings"].items()]
  cases += [["settings", {"lateInterest": None}], ["settings", {"reminderFeeTermsSince": None}], ["settings", {"unknownKey": 1}]]
  cases += [
    ["signature", {"sendToSigner": send, "signerEmail": address}] for send in (True, False) for address in (None, "", " ", "x", " a@b.se ")
  ]
  return cases


COMPANY_TEXTS = [None, "", " ", "x", "x" * 60, "x" * 61, f" {'x' * 100} ", "x" * 101, "\U0001f600" * 51, "å" * 31]
COMPANY_VALUES: dict[str, list[Any]] = {
  "name": COMPANY_TEXTS[1:],
  "addressLine1": COMPANY_TEXTS[1:],
  "addressLine2": COMPANY_TEXTS,
  "postalCode": ["", " ", "111 22", "11122", " 11122 ", "1112", "111  22", "111\u00a022", "11122\n", "١١١٢٢"],
  "city": COMPANY_TEXTS[1:],
  "email": ["", " ", "a@b.se", " a@b.se ", "a b@c.se", "a@b", "a@@b.se", "x" * 249 + "@b.se", "x" * 250 + "@b.se"],
  "phone": COMPANY_TEXTS,
  "vatRegistered": [True, False],
  "vatNumber": [None, "", " ", "SE556012579001", "SE 5560 1257 9001", "se556012-579001", "556012579001", "SE55601257900", "ſe556012579001"],
  "payout": [None, {"cashAccountId": "acc", "kind": "bankgiro"}],
}


def _company_cases(rng: random.Random) -> list[list[Any]]:
  company = FORMS["onboarding"]["company"]
  cases = [[{**company, "vatRegistered": True, field: value}] for field, values in COMPANY_VALUES.items() for value in values]
  return cases + [[{field: rng.choice(values) for field, values in COMPANY_VALUES.items()}] for _ in range(200)]


def _kyc_cases(rng: random.Random) -> list[list[Any]]:
  texts = [None, "", " ", "x", "Norge", "x" * 500, "x" * 501]
  return [
    [
      {"businessDescription": rng.choice(("", " x ", "xx", "x" * 500, "x" * 501, f" {'x' * 500} "))}
      | {flag: rng.choice((None, True, False)) for flag in ("invoicesAbroad", "pep", "sanctions")}
      | {f"{flag}Description": rng.choice(texts) for flag in ("invoicesAbroad", "pep", "sanctions")}
    ]
    for _ in range(200)
  ]


def _rules_cases(rng: random.Random) -> list[list[Any]]:
  dates = ["2026-10-04", "2026-10-05", "2026-02-30", "", "1899-01-01", "2024-02-29"]
  numbers = [*NUMBERS, 1_000_000_000, 1_000_000_000.01, 12.5]
  return [
    [
      {
        "minimumAmount": rng.choice(numbers),
        "defaultStartStep": "reminder",
        "reminderFeeTermsSince": rng.choice([None, *dates]),
        "lateInterest": rng.choice([None, {"percent": rng.choice(numbers), "agreedSince": rng.choice(dates)}]),
        "ladderMode": rng.choice((None, "off", "staged")),
      },
      {"today": "2026-10-04", "requireLadderChoice": rng.random() < 0.5},
    ]
    for _ in range(300)
  ]


def _account_cases() -> list[list[Any]]:
  accounts = ["1689", "1000", "1899", "1900", "1930", "1999", "2440", "168", "16890", "", "١٩٣٠"]
  return [[{"clearingAccount": a, "payoutAccount": b}] for a in accounts for b in accounts]


def _payout_cases(rng: random.Random) -> list[list[Any]]:
  def account(i: int) -> dict[str, Any]:
    return {
      "id": f"acc-{i}",
      "name": rng.choice((None, "Företagskonto")),
      "ledger_account": rng.choice(("1930", "1920", "1999", "1910", "1919", "1686", "19300")),
      "enabled": rng.random() < 0.8,
      "bankgiro": rng.choice((None, "", "5050-1055", "123-4566", "123", "505010551", "5050 1055")),
      "plusgiro": rng.choice((None, "4 77 22-4", "4-2", "45674", "123456789", "4567")),
      "clearing_number": rng.choice((None, "8327-9", "6000", "600", "832791")),
      "account_number": rng.choice((None, "", "914 123 456-7", "1", "1" * 28, "1" * 29, "1" * 30)),
    }

  return [[[account(i) for i in range(rng.randint(0, 3))]] for _ in range(150)]


ACTIONS = [
  "start", "pause", "resume", "withdraw", "dispute", "contest_dispute", "approve_step", "already_paid", "confirm_not_paid", "approve_legal_action",
  "decline_legal_action",
]  # fmt: skip


def _walk_cases(rng: random.Random, open_case: dict[str, Any]) -> list[list[Any]]:
  def step(i: int, minute: float) -> list[Any]:
    kind = rng.randrange(8)
    key = f"k-{rng.randrange(max(1, i))}" if rng.random() < 0.15 else f"k-{i}"
    amount = rng.choice((100, 250.5, 400, 999.99, 1000, 0.01, 1250))
    money = {"idempotencyKey": key, "date": "2026-10-04", "amount": amount}
    if kind < 4:
      action = rng.choice(ACTIONS if rng.random() < 0.3 else ACTIONS[1:7])
      named = rng.choice(("reminder", "collection")) if action == "start" else None
      return [minute, "caseAction", {"idempotencyKey": key, "action": action, "step": named, "message": None, "until": None}]
    if kind < 6:
      return [minute, "registerPayment", {**money, "paymentRef": f"pay-{rng.randrange(3)}", "description": None}]
    if kind == 6:
      return [minute, "revertPayment", {**money, "paymentRef": f"pay-{rng.randrange(3)}", "description": None}]
    return [minute, "registerCreditNote", {**money, "creditRef": f"cr-{i}"}]

  cases = []
  for n in range(200):
    minutes = sorted(rng.choice((0, 0.5, 1, 2, 4.99, 5, 6, 30, 1440)) for _ in range(rng.randint(1, 8)))
    claim = rng.choice((1000, 1250.5, 99.99, 1))
    body = {
      **open_case,
      "idempotencyKey": f"case-{n}",
      "startStep": rng.choice(("reminder", "reminder", "collection")),
      "invoice": {**open_case["invoice"], "ref": rng.choice(("inv-1", "a.b.c", "å" * 64)), "claimAmount": claim, "claimVatAmount": 0}
      | {"claimRemaining": rng.choice((claim, 0.5))},
    }
    cases.append([body, [step(i, minute) for i, minute in enumerate(minutes)]])
  return cases


def record(name: str, export: str, cases: list[list[Any]], oracle: str = ORACLE) -> Any:
  with tempfile.TemporaryDirectory() as tmp:
    fixture = Path(tmp) / "cases.json"
    fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
    text = subprocess.run(["node", str(RUN), oracle, export, str(fixture)], check=True, capture_output=True, text=True).stdout
  (OUT / f"{name}.expected.json.gz").write_bytes(gzip.compress(text.encode(), mtime=0))
  print(f"{name}: {len(cases)} cases")
  return json.loads(text)["cases"]


def main() -> None:
  rng = random.Random(SEED)
  record("collections_table", "table", [[]])
  record("collections_settlement_samples", "settlementSamples", [[]])
  fixtures = record("collections_connect_fixtures", "fixtures", [[]])[0]["result"]
  record("collections_contract_parse", "parse", _contract_cases(rng, fixtures))
  record("collections_form_parse", "parseForm", _form_cases(rng))
  record("collections_company_step", "validateCompanyStep", _company_cases(rng))
  record("collections_kyc_step", "validateKycStep", _kyc_cases(rng))
  record("collections_rules_step", "validateRulesStep", _rules_cases(rng))
  record("collections_booking_accounts", "validateBookingAccounts", _account_cases())
  record("collections_payout_options", "payoutOptions", _payout_cases(rng))
  record("collections_fake_walk", "walk", _walk_cases(rng, fixtures["openCase"]["request"]))


if __name__ == "__main__":
  main()
