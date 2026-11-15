"""Re-record the src/types/index.ts (platform.api.07) and src/types/skatteverket.ts (platform.api.08) parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_platform_types.py        # writes the *.expected.json.gz files

| Fixture (under platform/)              | TS (parity:types_oracle.ts)                     | Python                                  |
| -------------------------------------- | ----------------------------------------------- | --------------------------------------- |
| shared_types_values.expected.json.gz   | runtimeValues (the file's six runtime exports)  | api.common.shared_types constants        |
| shared_types_shapes.expected.json.gz   | typeShapes (the compiler's view of every type)  | api.common.shared_types aliases/TypedDicts |
| skatteverket_types_shapes.expected.json.gz | typeShapes("src/types/skatteverket.ts")     | api.common.skatteverket_types TypedDicts |

Neither takes input, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
PLATFORM = HERE.parents[3] / "services/api/src/api/tests/parity/platform"


def record(export: str, out: Path, tmp: Path, args: list[str] | None = None) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args or []}]}))
  subprocess.run(["node", str(RUN), "parity:types_oracle.ts", export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  PLATFORM.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("runtimeValues", PLATFORM / "shared_types_values.expected.json.gz", t)
    record("typeShapes", PLATFORM / "shared_types_shapes.expected.json.gz", t)
    record("typeShapes", PLATFORM / "skatteverket_types_shapes.expected.json.gz", t, ["src/types/skatteverket.ts"])


if __name__ == "__main__":
  main()
