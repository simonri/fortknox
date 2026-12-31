"""Record the webshop order advisories from Accounted (PLAN §6.2), on the seeded orders of record_webshops_booking.py.

docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_service.py   # writes webshops/orderWarnings"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

from record_webshops_booking import HERE, OUT, order

if __name__ == "__main__":
  rng = random.Random(1066)
  with tempfile.TemporaryDirectory() as directory:
    inputs = Path(directory) / "orderWarnings.input.json"
    inputs.write_text(json.dumps({"cases": [{"args": order(rng)[:2]} for _ in range(2000)]}))
    out = OUT / "orderWarnings.expected.json.gz"
    # The service reaches server-only modules: it loads with the react-server condition, as Next.js resolves it.
    oracle = ["parity:webshops_service_oracle.ts", "orderWarnings", str(inputs), "--out", str(out)]
    subprocess.run(["node", str(HERE / "run.mjs"), "--conditions", "react-server", *oracle], check=True)
