"""Re-record the invoicing parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing.py             # writes the *.expected.json.gz files

| Fixture (under invoicing/)                  | TS                                                   | Python                                         |
| ------------------------------------------- | ---------------------------------------------------- | ---------------------------------------------- |
| format_quote_number.expected.json.gz        | src/lib/invoices/quote-status.ts#formatQuoteNumber    | api.invoices.quote_status.format_quote_number   |
| is_quote_expired.expected.json.gz           | src/lib/invoices/quote-status.ts#isQuoteExpired       | api.invoices.quote_status.is_quote_expired      |
| effective_quote_status.expected.json.gz     | src/lib/invoices/quote-status.ts#effectiveQuoteStatus | api.invoices.quote_status.effective_quote_status |
| refresh_fx_to_sek.expected.json.gz          | invoicing_oracle.ts#refreshFxToSek (the route's toSek) | api.invoices.endpoints.refresh_fx_to_sek       |

The F/PF invoice numbering is ported from SQL, not TS, and pinned by tests/invoicing/test_pg_invoice_numbering.py.
The SEK twin composes roundOre (pinned by money/) with a double product; it gets one composition fixture.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261120
UNDEFINED = {"$undefined": True}


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def quote_number_cases() -> list[list[object]]:
  values = list(range(0, 1100)) + [9999, 10000, 12345, 99999, 100000, 2**31 - 1, 2**53 - 1]
  return [[v] for v in values]


def iso(d: date) -> str:
  return d.isoformat()


def quote_cases(rng: random.Random, n: int) -> list[list[object]]:
  statuses: list[object] = ["open", "accepted", "declined", None, "", "expired", UNDEFINED]
  base = date(2026, 6, 1)
  cases: list[list[object]] = []
  for status in statuses:
    for offset in (-400, -32, -1, 0, 1, 31, 365):
      for valid in (iso(base + timedelta(days=offset)), None, "", UNDEFINED):
        quote: dict[str, object] = {}
        if status is not UNDEFINED:
          quote["quote_status"] = status
        if valid is not UNDEFINED:
          quote["valid_until"] = valid
        cases.append([quote, iso(base)])
  for _ in range(n):
    today = base + timedelta(days=rng.randint(-800, 800))
    valid = today + timedelta(days=rng.randint(-5, 5))
    cases.append([{"quote_status": rng.choice(["open", "accepted", "declined", None]), "valid_until": rng.choice([iso(valid), None])}, iso(today)])
  return cases


def fx_cases(rng: random.Random, n: int) -> list[list[object]]:
  rates = [11.4567, 10.9876, 0.0954, 1.0, 9.99, 11.1111, 0.10425, 13.5, 0.7531]
  amounts = [0, 0.01, 0.05, 1.005, 2.675, 100, 12500, 9999.99, 1234.565, -100, -0.005]
  cases: list[list[object]] = [[a, r] for a in amounts for r in rates]
  for _ in range(n):
    amount = rng.randint(-10**8, 10**8) / 100
    rate = rng.randint(1, 2_000_000) / 10**rng.choice([4, 5, 6])
    cases.append([amount, rate])
  return cases


def main() -> None:
  rng = random.Random(SEED)
  OUT.mkdir(exist_ok=True)
  quote = "src/lib/invoices/quote-status.ts"
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record(quote, "formatQuoteNumber", quote_number_cases(), OUT / "format_quote_number.expected.json.gz", t)
    cases = quote_cases(rng, 2000)
    record(quote, "isQuoteExpired", cases, OUT / "is_quote_expired.expected.json.gz", t)
    record(quote, "effectiveQuoteStatus", cases, OUT / "effective_quote_status.expected.json.gz", t)
    record("parity:invoicing_oracle.ts", "refreshFxToSek", fx_cases(rng, 5000), OUT / "refresh_fx_to_sek.expected.json.gz", t)


if __name__ == "__main__":
  main()
