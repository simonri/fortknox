"""Re-record the invoicing.api.25 parity fixture from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_invoicing_api25.py  # writes the fixture below

Fixture (under invoicing/):
  peppol_daily_report.expected.json.gz
    TS:     invoicing_peppol_daily_report_oracle.ts#render (peppol-daily-report.ts renderPeppolDailyReport)
    Python: api.invoices.peppol_daily_report.render_peppol_daily_report

Seeded reports: instants over every month and both DST days, totals with and without öre in several currencies or
missing, names to escape or missing, long failure details, caps reached, missing or absent, and empty sections.
"""

import json
import random
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/invoicing"
SEED = 20261227

NAMES = ["Säljare AB", "A & B <i>", 'Citat "AB"', "O'Hara", "Ö-bolaget 🚀 AB"]


def iso(at: datetime) -> str:
  return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def delivery(rng: random.Random, until: datetime) -> dict[str, Any]:
  def at() -> str:
    return iso(until - timedelta(seconds=rng.randint(0, 86_400)))

  invoice = {
    "invoice_number": rng.choice(["F-1042", "7", None]),
    "total": rng.choice([12500, 100.5, 0, -250.25, 1234567.89, 0.005, None]),
    "currency": rng.choice(["SEK", "EUR", "usd", "", None]),
    "customer": rng.choice([None, {"name": None}, {"name": rng.choice(NAMES)}]),
  }
  return {
    "id": f"d-{rng.randint(1, 999)}",
    "company_id": f"company-{rng.randint(1, 8)}",
    "status": rng.choice(["submission_accepted", "failed", "no_route", "retryable_failure", "business_rejected"]),
    "status_at": at(),
    "status_detail": rng.choice([None, "", "BR-CO-15 <fel>", "å" * 250, "x" * 199 + "🚀 mer"]),
    "submitted_at": rng.choice([None, at()]),
    "provider_submission_id": rng.choice([None, "qv-123"]),
    "recipient_scheme": "0007",
    "recipient_identifier": "5560000001",
    "invoice": rng.choice([None, invoice, invoice, invoice]),
  }


def report(rng: random.Random) -> dict[str, Any]:
  until = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=rng.randint(0, 2 * 365 * 86_400))
  if rng.random() < 0.1:
    until = rng.choice([datetime(2026, 3, 29, 5, tzinfo=UTC), datetime(2026, 10, 25, 5, tzinfo=UTC)])

  def ids() -> list[str]:
    return [f"company-{n}" for n in rng.sample(range(1, 9), rng.randint(0, 3))]

  return {
    "since": iso(until - timedelta(days=1)),
    "until": iso(until),
    "sends": [delivery(rng, until) for _ in range(rng.randint(0, 4))],
    "failures": [delivery(rng, until) for _ in range(rng.randint(0, 3))],
    "month": [{"companyId": c, "sent": rng.randint(1, 12), "max": rng.choice([None, 0, 1, 10])} for c in ids()],
    "switchedOn": ids(),
    "paused": ids(),
    "newRequests": [{"companyId": c, "requestedAt": iso(until), "paying": rng.random() < 0.5} for c in ids()],
    "openRequests": rng.randint(0, 30),
    "inbound": rng.randint(0, 30),
    "names": {f"company-{n}": rng.choice(NAMES) for n in range(1, 9) if rng.random() < 0.7},
  }


def main() -> None:
  rng = random.Random(SEED)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "peppol_daily_report.json"
    inputs.write_text(json.dumps({"cases": [{"args": [report(rng)]} for _ in range(300)]}))
    out = OUT / "peppol_daily_report.expected.json.gz"
    subprocess.run(["node", str(RUN), "parity:invoicing_peppol_daily_report_oracle.ts", "render", str(inputs), "--out", str(out)], check=True)


if __name__ == "__main__":
  main()
