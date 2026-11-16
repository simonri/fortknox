"""Record the ledger.script.01 oracle: the taxonomy registry Accounted's generator writes (PLAN §6.2).

  docs/port/tools/parity/setup.sh                            # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_ledger_scripts.py # writes ledger/taxonomy_registry_k2_ab.expected.json.gz

Runs `scripts/generate-taxonomy-registry.ts --check` in the parity copy, so the recorded file is what Accounted's
generator produces from the same committed spec files (docs/reference/bokslut/, byte-identical in Fortknox), then
gzips src/lib/bokslut/ixbrl/taxonomy/generated/k2-ab-2024-09-12.json as it stands.

| Fixture (under ledger/)                  | TS                                       | Python                                               |
| ---------------------------------------- | ---------------------------------------- | ---------------------------------------------------- |
| taxonomy_registry_k2_ab.expected.json.gz | scripts/generate-taxonomy-registry.ts    | api.cli.ledger.taxonomy_registry.build_registry      |

The BAS number list behind scripts/generate-bas-account-numbers.ts is pinned by record_ledger.py's
bas_account_numbers fixture. Deterministic: gzip mtime 0, so a re-record reproduces the file byte for byte.
"""

import gzip
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
LEDGER = ROOT / "services/api/src/api/tests/parity/ledger"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
PARITY = Path(os.environ.get("PARITY_DIR") or CACHE / "fortknox" / "accounted-parity")
REGISTRY = "src/lib/bokslut/ixbrl/taxonomy/generated/k2-ab-2024-09-12.json"


def main() -> None:
  tsx = PARITY / "node_modules" / ".bin" / "tsx"
  subprocess.run([str(tsx), "scripts/generate-taxonomy-registry.ts", "--check"], cwd=PARITY, check=True)
  data = (PARITY / REGISTRY).read_bytes()
  out = LEDGER / "taxonomy_registry_k2_ab.expected.json.gz"
  out.write_bytes(gzip.compress(data, mtime=0))
  print(f"wrote {out.relative_to(ROOT)} ({len(data)} bytes raw)")


if __name__ == "__main__":
  main()
