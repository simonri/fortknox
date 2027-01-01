"""Record the agent.api.04 fixtures from Accounted (PLAN §6.2), on seeded cases.

docs/port/tools/parity/setup.sh                          # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_agent_api04.py     # writes tests/parity/agent/*.expected.json.gz"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/agent"

CATEGORIES = ["income_services", "expense_software", "expense_travel", "expense_representation", "expense_bank_fees", "expense_other", "private"]
CHOICES = [
  *(f"cat:{c}" for c in CATEGORIES),
  *("cat:expense_travel:persontransport", "cat:expense_travel:logi", "cand:0", "cand:0", "cand:1", "cand:2", "needs_review", "cand:99", None, 3),
]
TREATMENTS = ["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt", None]
ACCOUNTS = ["5410", "5420", "6540", "4535", "5800", "5810", "3001", "2893", "2013"]
UNDERLAG = [None, "", "  \n ", "Leverantör: Microsoft\nMoms 25 %: 107,09 kr", "  Kvitto: Åhléns 😀  "]


def some(rng: random.Random, key: str, values: list[Any], share: float = 0.8) -> dict[str, Any]:
  return {key: rng.choice(values)} if rng.random() < share else {}


def candidate(rng: random.Random) -> dict[str, Any]:
  return {
    "account": rng.choice(ACCOUNTS),
    "label": rng.choice(["Programvara", "Förbrukningsinventarier"]),
    "vatTreatment": rng.choice(TREATMENTS),
    "source": rng.choice(["counterparty_template", "mapping_rule", "history", "pattern"]),
    "confidence": rng.choice([0.9, 0.85, 0.625, 0.125, 0.005, 0, 1, round(rng.random(), 3)]),
    **some(rng, "matchReason", ["Bokfört 12 gånger", ""], 0.5),
  }


def pick(rng: random.Random) -> Any:
  if rng.random() < 0.03:
    return {}
  return {
    **some(rng, "reasoning", ["För att", "", 4], 0.9),
    "choice": rng.choice(CHOICES),
    **some(rng, "moms", ["sverige", "sverige", "utomlands", "omvand_eu", "omvand_utanfor_eu", "constructor", 1]),
    **some(rng, "confidence", ["high", "medium", "low", "hög"], 0.95),
  }


def selection(rng: random.Random) -> list[Any]:
  samples = rng.choice([None, 1, 1, 2, 3, 5, 0])
  pool = [pick(rng) for _ in range(2)]
  given = {
    "companyId": None,
    "transaction": {
      "description": rng.choice(["BUN MEE SAN FRANCISCO", "Kortköp", "RYANAIR"]),
      "amount": rng.choice([-499, -473.63, 1000, 0, -0.5, -1234567.89]),
      **some(rng, "merchantName", ["Biltema", None, ""]),
      **some(rng, "date", ["2026-08-12", None]),
      **some(rng, "currency", ["SEK", "USD", None]),
    },
    "candidates": [candidate(rng) for _ in range(rng.randrange(4))],
    "entityType": rng.choice(["aktiebolag", "enskild_firma"]),
    **some(rng, "vatRegistered", [True, True, False], 0.9),
    **({"underlag": found} if (found := rng.choice(UNDERLAG)) is not None else {}),
    **({"samples": samples} if samples is not None else {}),
  }
  return [given, [rng.choice(pool) for _ in range(5)]]


def extraction(rng: random.Random) -> Any:
  if rng.random() < 0.1:
    return rng.choice([None, {}])
  amounts = [20, 0, 349.005, "1 200", "99.50", None, -5]
  items = [{"description": " Pro plan "}, {"description": ""}, {"description": 4}, {}, {"description": "x" * 900}]
  return {
    **some(rng, "supplier", [{"name": "Vercel Inc"}, {"name": None}, {}, None]),
    **some(rng, "invoice", [{"invoiceDate": "2026-08-01", "currency": "USD"}, {"currency": None}, {"currency": ""}, None]),
    **some(rng, "totals", [{"total": rng.choice(amounts), "vatAmount": rng.choice(amounts)}, {"total": rng.choice(amounts)}, None]),
    **some(rng, "lineItems", [[rng.choice(items) for _ in range(rng.randrange(11))], "x", None]),
  }


def underlag(rng: random.Random) -> list[Any]:
  receipts = [
    {
      "merchant_name": rng.choice(["Biltema", None, ""]),
      "receipt_date": rng.choice(["2026-08-12", None]),
      "total_amount": rng.choice([499, 99.8, 0, None]),
      "vat_amount": rng.choice([99.8, 1.005, None]),
      "currency": rng.choice(["SEK", "EUR", None]),
      "is_restaurant": rng.choice([True, False, None]),
      "is_systembolaget": rng.choice([True, False, None]),
    }
    for _ in range(rng.randrange(3))
  ]
  inbox = [{"extracted_data": extraction(rng)} for _ in range(rng.randrange(3))]
  return [receipts, inbox, rng.choice([None, {"extracted_data": extraction(rng)}])]


def record(name: str, export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as directory:
    fixture = Path(directory) / "cases.json"
    fixture.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    command = ["node", HERE / "run.mjs", "parity:agent_select_account_oracle.ts", export, fixture, "--out", OUT / f"{name}.expected.json.gz"]
    subprocess.run(command, check=True)


if __name__ == "__main__":
  seeded = random.Random(20270101)
  record("selected_accounts", "selected", [selection(seeded) for _ in range(400)])
  record("gathered_underlag", "underlag", [underlag(seeded) for _ in range(300)])
