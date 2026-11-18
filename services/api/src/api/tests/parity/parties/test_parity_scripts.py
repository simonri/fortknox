"""parties.script.01 against Node (fixtures from docs/port/tools/parity/record_parties_scripts.py): the report files
and stdout of scripts/parties/eval-preclassifier.ts --no-llm and eval-selection.ts (rules only), byte for byte, over
seeded synthetic inputs. That pins the md5 split, the rules routers (classify_key, core_key), the scores and their
Math.round(x * 1e4) / 1e4, NaN as null in the report and as NaN in the summary line, the JS number formatting and
the slice semantics of --limit."""

import asyncio
import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from api.parties import eval_preclassifier, eval_selection

HERE = Path(__file__).parent

CASES = [
  ("scripts_golden", "scripts_golden", eval_preclassifier),
  ("scripts_golden_all_unsure", "scripts_golden_all_unsure", eval_preclassifier),
  ("scripts_selection", "scripts_selection", eval_selection),
  ("scripts_selection_limit_0", "scripts_selection", eval_selection),
  ("scripts_selection_limit_minus3", "scripts_selection", eval_selection),
]


def _run(module: Any, input_path: Path, out: Path, args: list[str]) -> list[str]:
  lines: list[str] = []
  if module is eval_preclassifier:
    asyncio.run(module.run(golden=str(input_path), out=str(out), batch_size=25, run_llm="--no-llm" not in args, log=lines.append))
  else:
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 300
    asyncio.run(module.run(gold=str(input_path), out=str(out), limit=limit, run_llm=False, log=lines.append))
  return lines


@pytest.mark.parametrize(("expected_name", "input_name", "module"), CASES, ids=[c[0] for c in CASES])
def test_report_and_stdout_match_accounted(expected_name: str, input_name: str, module: Any, tmp_path: Path) -> None:
  expected = json.loads(gzip.decompress((HERE / f"{expected_name}.expected.json.gz").read_bytes()).decode("utf-8"))
  input_path = HERE / f"{input_name}.input.jsonl"
  out = tmp_path / "report.json"
  lines = _run(module, input_path, out, expected["args"])
  report = out.read_text(encoding="utf-8").replace(json.dumps(str(input_path))[1:-1], "<INPUT>")
  assert report == expected["report"]
  stdout = "".join(line + "\n" for line in lines).replace(str(out), "<OUT>").replace(str(input_path), "<INPUT>")
  assert stdout == expected["stdout"]
