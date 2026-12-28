"""Records reconcileStatements (reports.api.07) against Node (reports_statement_reconciliation_oracle.ts):

  docs/port/tools/parity/setup.sh                                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_reports_statement_reconciliation.py   # writes statement_reconciliation.expected.json.gz

Each case is a change to Accounted's report books (tests/fixtures/report-books.ts), which api.tests.fixtures.report_books ports.
"""

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/reports/statement_reconciliation.expected.json.gz"

CLOSED, OPEN = "fp-2024", "fp-2025"
AB, EF, FORENING, IDEELL = "aktiebolag", "enskild_firma", "ekonomisk_forening", "ideell_forening"


def case(books: str, period: str, *extra: list[Any], entity_type: str | None = None, settings: bool = True, linked: bool = True) -> list[Any]:
  return [
    {"books": books, "entityType": entity_type or books, "period": period, "extra": list(extra), "settings": settings, "closingLinked": linked}
  ]


def cost(amount: float) -> list[list[Any]]:
  """A cost booked past the resultatavslut: the declaration takes it and konto 2099 does not."""
  return [["5010", amount, 0], ["1930", 0, amount]]


CASES = [
  # Closed and open years of every form with a declaration.
  *(case(form, period) for form in (AB, FORENING, EF) for period in (CLOSED, OPEN)),
  # An enskild firma whose result was closed to 2099: the NE-bilaga agrees with it.
  *(case(AB, period, entity_type=EF) for period in (CLOSED, OPEN)),
  # No declaration for the form.
  *(case(AB, period, entity_type=IDEELL) for period in (CLOSED, OPEN)),
  # Disagreements: within the two kronor of öre truncation, just past them, and past the result into a loss.
  *(case(form, CLOSED, *cost(amount), entity_type=entity_type) for form, entity_type in ((AB, AB), (AB, EF)) for amount in (1.5, 2.99, 4, 1234.56, 40000.5)),
  # The same in an open year is not flagged.
  case(AB, OPEN, *cost(1234.56)),
  # A result booked on 2099 by hand, to the debit side.
  case(AB, CLOSED, ["2099", 50000.75, 0], ["1930", 0, 50000.75]),
  # A closed year without its closing entry: the generator fails.
  *(case(AB, CLOSED, entity_type=form, linked=False) for form in (AB, EF, IDEELL)),
  # No settings row: the company's own form, and the declarations read their identity from nothing.
  *(case(AB, CLOSED, entity_type=form, settings=False) for form in (AB, EF, IDEELL)),
]


def main() -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in CASES]}))
    command = ["node", str(HERE / "run.mjs"), "parity:reports_statement_reconciliation_oracle.ts", "reconcile", str(inputs), "--out", str(OUT)]
    subprocess.run([*command, "--conditions", "react-server"], check=True)


if __name__ == "__main__":
  main()
