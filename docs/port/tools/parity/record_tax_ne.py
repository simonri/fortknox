"""Record the tax.api.02 parity fixtures from Accounted (PLAN §6.2): the NE-bilaga, its SRU files and their encoding.

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tax_ne.py             # writes the ne_*.expected.json.gz files

| Fixture (under tax/)  | TS                                  | Python                                                    |
| --------------------- | ----------------------------------- | --------------------------------------------------------- |
| ne_tables...          | parity:tax_ne_oracle.ts#tables      | api.tax.ne_bilaga.engine / types / sru_generator          |
| ne_declaration...     | parity:tax_ne_oracle.ts#declaration | api.tax.ne_bilaga.engine, api.tax.ne_bilaga.sru_generator |
| ne_sru_encoding...    | parity:tax_ne_oracle.ts#encoded     | api.tax.sru.encoding                                      |
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TAX = HERE.parents[3] / "services/api/src/api/tests/parity/tax"

# Accounts the form and the adjustments treat in a way of their own; the rest are drawn at random.
SPECIAL = ["2010", "2050", "2091", "2510", "1291", "2410", "30011", "6072", "6992", "8314", "8423", "8811", "8819", "8820", "8852", "8860", "8870", "8910", "8999"]


def _amount(rng: random.Random) -> int:
  """An amount in öre: whole kronor half the time."""
  kronor = rng.choice([0, rng.randint(1, 9), rng.randint(10, 9_999), rng.randint(10_000, 900_000)])
  return kronor * 100 + (rng.randint(0, 99) if rng.random() < 0.5 else 0)


def _row(account: str, closing: int) -> dict[str, object]:
  """A trial balance row from debit-positive öre."""
  row: dict[str, object] = {"account_number": account, "account_name": "" if account.endswith("7") else f"Konto för {account}"}
  row |= {"closing_debit": max(closing, 0) / 100, "closing_credit": max(-closing, 0) / 100}
  return row


def _rows(rng: random.Random) -> list[dict[str, object]]:
  # A third of the years hold only accounts with a ruta most likely mapped, so files without blockers are common too.
  pools = [
    ([str(n) for n in range(1000, 3000)], 5),
    ([str(n) for n in range(3000, 4000)], 5),
    ([str(n) for n in range(4000, 7700)], 7),
    ([str(n) for n in range(7700, 9000)], 5 if rng.random() < 0.7 else 0),
    (SPECIAL, 3 if rng.random() < 0.7 else 0),
  ]
  accounts = {account for pool, most in pools for account in rng.sample(pool, rng.randint(0, most))}
  return [_row(a, _amount(rng) * (-1 if (a[0] in "23") != (rng.random() < 0.2) else 1)) for a in sorted(accounts)]


def declaration_cases() -> list[list[object]]:
  rng = random.Random(20261224)
  cases: list[list[object]] = []
  for _ in range(600):
    start, end = rng.choice([("2025-01-01", "2025-12-31"), ("2024-01-01", "2024-12-31"), ("2024-05-01", "2025-04-30"), ("2025-07-01", "2026-06-30")])
    saved = [
      {"source_key": "account:6072", "included": rng.random() < 0.5, "amount": 1},
      {"source_key": "manual:non_deductible_expenses", "included": True, "amount": rng.choice([0, 750.55])},
      {"source_key": "manual:non_taxable_income", "included": True, "amount": rng.choice([0, "99.90"])},
    ]
    settings = {
      "company_name": rng.choice(["Testfirman", "Å#ngström\r\n& Söner", "B" * 260, "", None]),
      "org_number": rng.choice(["199001019802", "900101-9802", "240161+9808"]),
      "entity_type": "enskild_firma",
      "address_line1": rng.choice(["Testgatan 1", "", None]),
      "postal_code": rng.choice(["111 22", "11122", None]),
      "city": rng.choice(["Stockholm", None]),
      "email": rng.choice(["test@example.com", "", None]),
    }
    period = {"id": "now", "name": f"Räkenskapsår {start[:4]}", "period_start": start, "period_end": end, "is_closed": rng.random() < 0.7}
    cases.append([{"period": period, "settings": settings, "rows": _rows(rng), "saved_adjustments": rng.sample(saved, rng.randint(0, 3))}])
  return cases


def record(export: str, cases: list[list[object]], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = TAX / f"{name}.expected.json.gz"
  subprocess.run(["node", str(RUN), "parity:tax_ne_oracle.ts", export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  texts: list[list[object]] = [["".join(chr(n) for n in range(256))], ["Östgöta Träförädling"], ["1 000 € \u2013 \u0100"], ["a\U0001f600b"], [""]]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("tables", [[]], "ne_tables", t)
    record("declaration", declaration_cases(), "ne_declaration", t)
    record("encoded", texts, "ne_sru_encoding", t)


if __name__ == "__main__":
  main()
