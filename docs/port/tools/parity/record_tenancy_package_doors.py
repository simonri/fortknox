"""Re-record the tenancy.api.07 (part 2) parity fixtures from Accounted (PLAN §6.2): the package door table and its
matchers, the PACKAGE_OFF refusal builders and the permission catalog.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy_package_doors.py   # writes the *.expected.json.gz files

| Fixture (under tenancy/)                 | TS (oracle: tenancy_package_doors_oracle.ts)          | Python                                   |
| ---------------------------------------- | ----------------------------------------------------- | ---------------------------------------- |
| package_doors_values.expected.json.gz    | package-doors.ts values, permissions/catalog.ts       | api.companies.modules.package_doors,     |
|                                          |                                                       | api.companies.member_permissions.catalog |
| package_door_lookups.expected.json.gz    | every package-doors.ts matcher over one key           | api.companies.modules.package_doors      |
| package_off_refusal.expected.json.gz     | package-gate.ts packageOffRefusal, packageOffToolError | api.companies.modules.package_gate       |

The door keys come from the TS file itself, so a re-record against the same Accounted commit reproduces the files byte
for byte.
"""

import json
import re
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
PIN_HEAD = re.search(r"^head=(\S+)", (HERE.parents[1] / "PIN").read_text(), re.M).group(1)  # type: ignore[union-attr]
SOURCE = Path.home() / f".cache/fortknox/accounted-{PIN_HEAD}/src/lib/modules/package-doors.ts"

SWITCHABLE = ["bank", "customer-invoices", "supplier-invoices-and-payments", "receipts-and-documents", "expenses", "payroll", "assets", "pos-and-webshop"]

EXTRA_KEYS = [
  "POST /api/bookkeeping/journal-entries",
  "POST /api/invoices/abc",
  "POST /api/invoices/abc/convert/extra",
  "GET /api/invoices",
  "PUT /api/invoices",
  "POST /api/extensions/ext/unknown/connect",
  "POST /api/extensions/ext/zettle/x",
  "POST /api/nope",
  "POST /api",
  "POST",
  "",
  "op:nothing.here",
  "mcp:gnubok_nothing",
  "pending:enable_package",
  "pending:disable_package",
  "pending:create_voucher",
]


def door_keys() -> list[str]:
  return re.findall(r"^    '((?:POST|PUT|PATCH|DELETE) /api/[^']*|(?:op|mcp|pending):[^']*)',$", SOURCE.read_text(), re.M)


def lookup_cases() -> list[dict]:
  keys = door_keys()
  concrete = [re.sub(r":[A-Za-z_]+\*?", "sample-0001", k) for k in keys if " " in k]
  ops = [k[3:] for k in keys if k.startswith("op:")]
  cases: list[dict] = []
  for key in [*keys, *concrete, *EXTRA_KEYS]:
    cases.append({"args": [key, None]})
  for i, key in enumerate([*keys, *EXTRA_KEYS]):
    cases.append({"args": [key, ops[i % len(ops)]]})
  return cases


def record(export: str, fixture: list[dict], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": fixture}, f)
    path = f.name
  subprocess.run(["node", str(RUN), "parity:tenancy_package_doors_oracle.ts", export, path, "--out", str(TENANCY / out)], check=True)
  Path(path).unlink()


def main() -> None:
  record("doorsValues", [{"args": []}], "package_doors_values.expected.json.gz")
  record("doorLookups", lookup_cases(), "package_door_lookups.expected.json.gz")
  record(
    "refusal",
    [{"args": [p, r]} for p in SWITCHABLE for r in ("turned_off_by_company", "off_in_profile")],
    "package_off_refusal.expected.json.gz",
  )


if __name__ == "__main__":
  main()
