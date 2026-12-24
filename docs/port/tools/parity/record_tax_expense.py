"""Record the tax.api.03 parity fixtures from Accounted (PLAN §6.2): the keyword categories and their names.

  docs/port/tools/parity/setup.sh                                # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tax_expense.py        # writes the expense_*.expected.json.gz files

| Fixture (under tax/)     | TS                                          | Python                                                   |
| ------------------------ | ------------------------------------------- | -------------------------------------------------------- |
| expense_keywords...      | parity:tax_expense_oracle.ts#keywords       | api.tax.expense_warnings suggest_category, MEAL_PATTERN  |
| expense_display_names... | parity:tax_expense_oracle.ts#displayName    | api.tax.expense_warnings.get_category_display_name       |
"""

import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TAX = HERE.parents[3] / "services/api/src/api/tests/parity/tax"
SOURCE = HERE.parents[3] / "apps/web/src/lib/tax/expense-warnings.ts"


def words() -> list[str]:
  """Every keyword of every pattern in the TS file."""
  return [word for source in re.findall(r"/([^/\n]+)/i\b", SOURCE.read_text()) for word in source.split("|")]


def keyword_cases() -> list[str]:
  """Each keyword as written, in capitals, inside a longer text and a letter short; pairs of keywords, where the first
  pattern wins; and each letter replaced by every character Python's IGNORECASE takes for it."""
  rng = random.Random(20261224)
  known = words()
  cases = ["", "ICA Maxi"]
  for word in known:
    cases += [word, word.upper(), f"KORT 123 {word.title()}*STHLM", word[:-1], word.replace(" ", "  ")]
  cases += [" ".join(rng.sample(known, 2)) for _ in range(300)]
  for letter in sorted(set("".join(known)) - {" "}):
    folds = re.compile(letter, re.IGNORECASE)
    word = next(w for w in known if letter in w)
    cases += [word.replace(letter, chr(n)) for n in range(sys.maxunicode + 1) if not 0xD800 <= n <= 0xDFFF and folds.fullmatch(chr(n))]
  return cases


def record(export: str, cases: list[str], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": [case]} for case in cases]}))
  out = TAX / f"{name}.expected.json.gz"
  subprocess.run(["node", str(RUN), "parity:tax_expense_oracle.ts", export, str(inputs), "--out", str(out)], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  names = re.findall(r"^\s*(\w+): [\"']", SOURCE.read_text().partition("const names")[2], re.MULTILINE)
  with tempfile.TemporaryDirectory() as tmp:
    record("keywords", keyword_cases(), "expense_keywords", Path(tmp))
    record("displayName", [*names, "expense_representation", ""], "expense_display_names", Path(tmp))


if __name__ == "__main__":
  main()
