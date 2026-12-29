"""Record the corporate.api.04 (part 1) fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_corporate_api04_owner_tax.py    # writes the owner_loans_*.expected.json.gz"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from itertools import product
from pathlib import Path
from typing import Any

from record_corporate_api02_ku31_xml import HERE, ORGS, OUT, common_input
from record_corporate_api02_ku31_xml import recipient as ku31_recipient
from record_corporate_api03_owner_tax import k10

DAYS = ["2025-01-01", "2026-03-01", "2026-06-30", "2026-12-31", "2027-01-15"]
COMPANIES = [{"name": "Exempel AB", "org_number": "5560000001"}, {"name": "Ek & Berg <AB>", "org_number": None}]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = "parity:corporate_api04_owner_tax_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), oracle, export, str(inputs), "--out", str(OUT / f"owner_loans_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def ku20_file(rng: random.Random) -> dict[str, Any]:
  def recipient(number: int) -> dict[str, Any]:
    row = ku31_recipient(rng, number)
    interest = row.pop("amount")
    tax = rng.choice([0, int(interest * 0.3)]) if rng.random() < 0.93 else rng.choice([-1, 0.5, interest + 1])
    return {**row, "interest": interest, "tax_withheld": tax, "delagare": rng.random() < 0.6}

  numbers = rng.sample(range(1, 30), rng.randint(0, 4) or rng.randint(0, 4))
  return {**common_input(rng), "recipients": [recipient(n) for n in numbers]}


def bans() -> Iterable[list[Any]]:
  relations = ["none", "group_insider", "related_person", "controlled_entity"]
  exceptions = ["none", "group_company", "business_loan", "dispensation"]
  facts = [(None, False, False), (0, False, False), (0.99, False, False), (1, False, False), (60, True, False), (None, False, True), (0.5, True, True)]
  for direction, kind, relation, exception, party_kind, (pct, board, ceo) in product(
    ["lends", "borrows"], ["loan", "security"], relations, exceptions, ["person", "company"], facts
  ):
    loan = {"direction": direction, "kind": kind, "relation": relation, "exception": exception, "party_kind": party_kind}
    yield [{**loan, "holder_capital_pct": pct, "is_board": board, "is_ceo": ceo}]


def register(rng: random.Random) -> list[Any]:
  accounts = ["1360", "1685", "2393", "2893"]
  loans = [
    {
      "id": f"loan-{n}",
      "kind": rng.choice(["loan", "loan", "loan", "security"]),
      "account": rng.choice([*accounts, *accounts, None]),
      "outstanding": rng.choice([0, 0.1, 0.2, 50_000, 1_234.56]),
      "status": rng.choice(["active", "active", "repaid", "cancelled"]),
      "start_date": rng.choice(DAYS),
      "repaid_on": rng.choice([None, None, *DAYS]),
    }
    for n in range(rng.randint(0, 7))
  ]
  balances = {account: rng.choice([None, 0, 50_000, -50_000, -0.3, 0.3, -1_234.56]) for account in accounts if rng.random() < 0.9}
  return [loans, balances, rng.choice(DAYS)]


def k10_document(rng: random.Random) -> list[Any]:
  famans = {"value": rng.random() < 0.7, "confirmed": rng.random() < 0.5}
  figures = k10(rng)
  warnings = [{"code": f"W{n}", "message_sv": f"Kontrollera rad {n} & belopp."} for n in range(rng.randint(0, 2))]
  owner = {
    "name": rng.choice(["Anna Ek", "Bo <Åberg>"]),
    "identity": rng.choice([None, "XXXXXXXX-1234"]),
    "shares_at_start": figures["shares_at_start"],
    "warnings": warnings,
  }
  year = {"income_year": 2026, "famansforetag": famans, "total_shares_at_start": figures["total_shares_at_start"]}
  return [{"company": rng.choice(COMPANIES), "year": year, "owner": owner, "generated_at": "2026-10-29"}, figures]


def list_document(rng: random.Random) -> list[Any]:
  rows = [
    {
      "owner_loan_id": f"loan-{n}",
      "party_name": rng.choice(["Anna Ek", "Bolag & Co <AB>"]),
      "kind": rng.choice(["loan", "security"]),
      "relation_sv": rng.choice(["Aktieägare, Styrelseledamot", "Närstående (make, sambo eller släkting)"]),
      "start_date": rng.choice(DAYS),
      "principal": rng.choice([50_000, 1_234_567.891, 0.5]),
      "outstanding": rng.choice([0, 1_000.1]),
      "interest_rate": rng.choice([None, 0, 4.5, 2.555]),
      "terms": rng.choice([None, "", "Amorteras månadsvis."]),
      "exception_sv": "Dispens från Skatteverket (21 kap. 8 § ABL)",
      "exception_note": rng.choice([None, "", "Beslut 2026-01-02"]),
      "status": (status := rng.choice(["active", "repaid"])),
      "repaid_on": "2026-06-30" if status == "repaid" else None,
    }
    for n in range(rng.randint(0, 4))
  ]
  return [{"company": rng.choice(COMPANIES), "year": 2026, "rows": rows, "generated_at": "2026-10-29"}]


def main() -> None:
  rng = random.Random(20261231)
  payer = {"payer_org_number": ORGS[0], "payer_name": "Exempel AB"}
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "file", [[{**ku20_file(rng), **(payer if n % 2 else {})}] for n in range(400)])
    record(tmp, "loan_ban", bans())
    record(tmp, "reconcile", [register(rng) for _ in range(300)])
    record(tmp, "k10_pdf", [k10_document(rng) for _ in range(30)])
    record(tmp, "special_list_pdf", [list_document(rng) for _ in range(30)])
    record(tmp, "vocabulary", [[]])


if __name__ == "__main__":
  main()
