"""Convert Accounted's payroll golden snapshot (src/lib/salary/__tests__/__snapshots__/run-calculation-golden.test.ts.snap)
into the parity fixture tests/parity/salary/run_calculation_golden.expected.json.gz.

The snapshot is what Accounted's own suite recorded; nothing is recomputed here. Every rendered line is canonical JSON,
kept as parsed objects. Each scenario ("A".."D") holds:

- result: what runSalaryCalculation answered;
- engine_calls: [{input, line_items}], in call order (input.taxRates is the number of table rows);
- salary_runs, salary_line_items: the stored rows;
- salary_run_employees: [{row, steps}], steps being calculation_breakdown.steps.

A null column is absent. Scenario C (a refused run) holds only its result.

Usage: python3 docs/port/tools/parity/convert_payroll_golden.py [accounted tree]
"""

import gzip
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SNAPSHOT = "src/lib/salary/__tests__/__snapshots__/run-calculation-golden.test.ts.snap"
TARGET = ROOT / "services/api/src/api/tests/parity/salary/run_calculation_golden.expected.json.gz"
NESTED = {"engine calls": ("input", "line_items"), "salary_run_employees": ("row", "steps")}


def parse_rendered(text: str) -> dict:
  scenario: dict = {}
  section = ""
  for line in text.split("\n"):
    if line.startswith("# "):
      section = line[2:]
      scenario[section.replace(" ", "_")] = []
      continue
    rows = scenario[section.replace(" ", "_")]
    value = json.loads(line)
    if section not in NESTED:
      rows.append(value)
    elif line.startswith("  "):
      rows[-1][NESTED[section][1]].append(value)
    else:
      rows.append({NESTED[section][0]: value, NESTED[section][1]: []})
  [scenario["result"]] = scenario["result"]
  return scenario


def main() -> None:
  tree = Path(sys.argv[1] if len(sys.argv) > 1 else "/home/simon/.cache/fortknox/accounted-f55bc8614")
  fixture = {}
  for name, body in re.findall(r"^exports\[`[^`]* > (\w): [^`]*`\] = `\n(.*?)\n`;$", (tree / SNAPSHOT).read_text(), re.S | re.M):
    text = re.sub(r"\\([\\`$])", r"\1", body)
    # A string snapshot is quoted; an object one is pretty-format, JSON but for its trailing commas.
    fixture[name] = parse_rendered(text[1:-1]) if text.startswith('"') else {"result": json.loads(re.sub(r",(\n\s*[}\]])", r"\1", text))}
  TARGET.write_bytes(gzip.compress(json.dumps(fixture, ensure_ascii=False, sort_keys=True).encode(), mtime=0))
  print({name: {key: len(rows) for key, rows in scenario.items()} for name, scenario in fixture.items()})


if __name__ == "__main__":
  main()
