"""Re-record the invoicing parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing.py             # writes the *.expected.json.gz files

| Fixture (under invoicing/)                  | TS                                                   | Python                                         |
| ------------------------------------------- | ---------------------------------------------------- | ---------------------------------------------- |
| format_quote_number.expected.json.gz        | src/lib/invoices/quote-status.ts#formatQuoteNumber    | api.invoices.quote_status.format_quote_number   |
| is_quote_expired.expected.json.gz           | src/lib/invoices/quote-status.ts#isQuoteExpired       | api.invoices.quote_status.is_quote_expired      |
| effective_quote_status.expected.json.gz     | src/lib/invoices/quote-status.ts#effectiveQuoteStatus | api.invoices.quote_status.effective_quote_status |

The F/PF invoice numbering is ported from SQL, not TS, and pinned by tests/invoicing/test_pg_invoice_numbering.py.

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
  values = list(range(1100)) + [9999, 10000, 12345, 99999, 100000, 2**31 - 1, 2**53 - 1]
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


if __name__ == "__main__":
  main()
