"""Re-record the tenancy.api.06 parity fixtures of src/lib/modules from Accounted (PLAN §6.2): the manifest, package and
profile data, and the capabilities resolver over a seeded input matrix.

  docs/port/tools/parity/setup.sh                                   # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy_modules.py       # writes the *.expected.json.gz files

| Fixture (under tenancy/)                | TS (oracle: tenancy_modules_oracle.ts)                     | Python                                       |
| --------------------------------------- | ---------------------------------------------------------- | -------------------------------------------- |
| modules_values.expected.json.gz         | manifest, packages, profiles, resolve values               | api.companies.modules.*, api.companies.profiles |
| resolve_capabilities.expected.json.gz   | capabilities.ts resolveCapabilities (+ published, digest, surface) | api.companies.modules.capabilities     |

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
SEED = 20261208

KEYS = ["ai", "bank_sync", "skatteverket", "collections", "email_send"]
PACKAGES = [
  "bookkeeping",
  "bank",
  "customer-invoices",
  "supplier-invoices-and-payments",
  "receipts-and-documents",
  "expenses",
  "payroll",
  "assets",
  "pos-and-webshop",
]
PROFILES = [
  None,
  {"id": "sole-trader", "version": 1},
  {"id": "limited-company-no-employees", "version": 1},
  {"id": "limited-company-with-employees", "version": 1},
  {"id": "retail", "version": 1},
  {"id": "association", "version": 1},
  {"id": "standard", "version": 1},
  {"id": "retail", "version": 9},
  {"id": "unknown-profile", "version": 1},
  {"id": "retail", "version": None},
]


def subset(rng: random.Random, items: list[str], p: float) -> list[str]:
  return [x for x in items if rng.random() < p]


def cases() -> list[dict]:
  rng = random.Random(SEED)
  out: list[dict] = []
  for i in range(400):
    case: dict = {
      "jurisdiction": rng.choice(["SE", "SE", "SE", "NO", None]),
      "ledgerCurrency": rng.choice(["SEK", "NOK", None]),
      "entityType": rng.choice(["aktiebolag", "enskild_firma", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening", "handelsbolag", None]),
      "paysSalaries": rng.choice([None, True, False]),
      "entitled": KEYS if i % 4 == 0 else subset(rng, KEYS, 0.7),
      "disabled": [] if i % 3 == 0 else subset(rng, KEYS, 0.2),
      "selfHosted": rng.random() < 0.25,
    }
    profile = rng.choice(PROFILES)
    if profile is not None or rng.random() < 0.5:
      case["profile"] = profile
    if rng.random() < 0.6:
      case["packageChoices"] = {p: rng.random() < 0.5 for p in subset(rng, PACKAGES, 0.3)}
    if rng.random() < 0.5:
      case["openObligations"] = {p: subset(rng, ["active_bank_connection", "open_salary_runs", "active_assets"], 0.5) for p in subset(rng, PACKAGES, 0.5)}
    if rng.random() < 0.5:
      case["rolloutParts"] = {"commitments": rng.random() < 0.5}
    out.append({"args": [case]})
  return out


def record(export: str, fixture: list[dict], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": fixture}, f)
    path = f.name
  subprocess.run(["node", str(RUN), "parity:tenancy_modules_oracle.ts", export, path, "--out", str(TENANCY / out)], check=True)
  Path(path).unlink()


def main() -> None:
  record("moduleValues", [{"args": []}], "modules_values.expected.json.gz")
  record("resolveCapabilitiesOracle", cases(), "resolve_capabilities.expected.json.gz")


if __name__ == "__main__":
  main()
