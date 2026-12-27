"""Record the closing.api.11 (part 3) fixture from Accounted (PLAN §6.2): the business event of a bokslutsdisposition.

  docs/port/tools/parity/setup.sh                                           # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api11_business_event.py  # writes one .expected.json.gz
"""

import json
import os
import subprocess
import tempfile
from itertools import product
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing/disposition_business_event.expected.json.gz"
MODULE = "src/lib/bokslut/dispositions-business-event.ts"
RELEASE = "0123456789abcdef0123456789abcdef01234567"

KINDS = [
  "bolagsskatt",
  "periodiseringsfond_avsattning",
  "periodiseringsfond_ateforing",
  "overavskrivningar",
  "sarskild_loneskatt",
  "uppskjuten_skatt_kap29",
  "fond_for_utvecklingsutgifter",
]
AMOUNTS = [0, 20250, -8000, 2426.37, -0.01]
LINK_BASES = [
  {"link_basis": "user_created", "link_evidence": None},
  {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": "00000000-0000-4000-8000-0000000c0001"}},
  {"link_basis": "client_asserted", "link_evidence": {"actor_type": "api_key"}},
]


def main() -> None:
  cases = [
    {"args": [{"disposition": kind, "fiscalPeriodId": "fp-2025", "periodEnd": "2025-12-31", "amount": amount, "linkBasis": basis}]}
    for kind, amount, basis in product(KINDS, AMOUNTS, LINK_BASES)
  ]
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "inputs.json"
    inputs.write_text(json.dumps({"cases": cases}))
    command = ["node", str(HERE / "run.mjs"), MODULE, "yearEndDispositionBusinessEvent", str(inputs), "--out", str(OUT)]
    subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC", "VERCEL_GIT_COMMIT_SHA": RELEASE})


if __name__ == "__main__":
  main()
