"""Re-record the parity fixtures of events.delta.01 from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_events_delta01.py   # writes the *.expected.json.gz files

| Fixture                                  | TS (parity:events_delta01_oracle.ts)              | Python                                    |
| ---------------------------------------- | ------------------------------------------------- | ----------------------------------------- |
| events/invoicer_role.expected.json.gz    | invoicerRoleValues (INVOICER_ROLE, *_API_SCOPES)  | api.auth.invoicer_role (stub, ruling 1)   |
| events/role_allows_scope.expected.json.gz | roleAllowsScopeCase (every role x scope below)   | api.auth.invoicer_role.role_allows_scope  |

Pass `--dir <copy>` (forwarded to run.mjs) to record from another parity copy.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
EVENTS = HERE.parents[3] / "services/api/src/api/tests/parity/events"

ROLES: list[object] = ["owner", "admin", "member", "viewer", "invoicer", "Invoicer", "", None]
SCOPES: list[object] = [
  "events:read", "customers:read", "customers:write", "invoices:read", "invoices:draft", "invoices:write", "articles:read",
  "articles:write", "webhooks:manage", "payroll:read", "agent:read", "authenticated", None,
]  # fmt: skip


def record(export: str, cases: list[list[object]], out: Path, tmp: Path, extra: list[str]) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  subprocess.run(["node", str(RUN), "parity:events_delta01_oracle.ts", export, str(inputs), "--out", str(out), *extra], check=True)


def main() -> None:
  extra = sys.argv[1:]
  EVENTS.mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("invoicerRoleValues", [[]], EVENTS / "invoicer_role.expected.json.gz", t, extra)
    record("roleAllowsScopeCase", [[role, scope] for role in ROLES for scope in SCOPES], EVENTS / "role_allows_scope.expected.json.gz", t, extra)


if __name__ == "__main__":
  main()
