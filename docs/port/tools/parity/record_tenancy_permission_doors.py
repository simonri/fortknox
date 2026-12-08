"""Re-record the tenancy.api.08 (part 1) parity fixtures from Accounted (PLAN §6.2): the permission door tables and
their matchers, the preset exceptions, the mandate derivation and the shadow's reading of a tool failure.

  docs/port/tools/parity/setup.sh                                        # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_tenancy_permission_doors.py   # writes the *.expected.json.gz files

| Fixture (under tenancy/)                      | TS (oracle: tenancy_permission_doors_oracle.ts)     | Python                          |
| --------------------------------------------- | --------------------------------------------------- | ------------------------------- |
| permission_doors_values.expected.json.gz      | doors.ts tables, preset-exceptions.ts lists         | member_permissions.doors,       |
|                                               |                                                     | member_permissions.preset_exceptions |
| permission_session_doors.expected.json.gz     | sessionRuleForKey, sessionRouteDoor, sessionRequestDoor | member_permissions.doors     |
| permission_other_doors.expected.json.gz       | operationDoor, v1EndpointDoor, pendingTypeDoor, scopeDoorSpec | member_permissions.doors |
| permission_preset_exception.expected.json.gz  | presetExceptionFor                                  | member_permissions.preset_exceptions |
| permission_mandate.expected.json.gz           | deriveMandate                                       | member_permissions.mandate      |
| permission_tool_failure.expected.json.gz      | shadow.ts todayFromToolFailure                      | member_permissions.shadow       |

The keys come from the TS files themselves and the inputs from a fixed seed, so a re-record against the same Accounted
commit reproduces the files byte for byte.
"""

import json
import random
import re
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
TENANCY = HERE.parents[3] / "services/api/src/api/tests/parity/tenancy"
PIN_HEAD = re.search(r"^head=(\S+)", (HERE.parents[1] / "PIN").read_text(), re.M).group(1)  # type: ignore[union-attr]
LIB = Path.home() / f".cache/fortknox/accounted-{PIN_HEAD}/src/lib"
DOORS = (LIB / "permissions/doors.ts").read_text()
EXCEPTIONS = (LIB / "permissions/preset-exceptions.ts").read_text()
EQUIVALENCE = (LIB / "permissions/__tests__/preset-equivalence.test.ts").read_text()

METHODS = ["POST", "PUT", "PATCH", "DELETE"]
ROLES = ["owner", "admin", "member", "viewer", "invoicer", "superuser", ""]
EDGE_KEYS = ["POST /api", "POST /api/nope", "GET /api/invoices", "POST /api/invoices/:id/send", "post /api/invoices", "POST /api/assets/abc/dispose"]


def table_keys(name: str) -> list[str]:
  body = re.search(r"export const " + name + r"\b.*?\n\s*\}\)\n", DOORS, re.S).group(0)  # type: ignore[union-attr]
  keys = re.findall(r"^\s+(?:'([^']+)'|\[`([^`]+)`\]|(\w+)):", body, re.M)
  return [(a or b or c).replace("${V1}", "/api/v1/companies/:companyId") for a, b, c in keys]


# Every scope of the pinned catalogue: SCOPE_DOORS is a Record<ApiKeyScope, ...>, keyed by each.
SCOPES = table_keys("SCOPE_DOORS")


def quoted_keys(source: str) -> list[str]:
  return re.findall(r"'((?:POST|PUT|PATCH|DELETE) /api/[^']*)'", source)


def concrete(path: str) -> str:
  return re.sub(r":[A-Za-z_]+\*?", "sample-0001", path)


def session_cases() -> list[dict]:
  keys: list[str] = []
  for rule in table_keys("SESSION_DOOR_RULES"):
    keys.extend([rule] if " " in rule else [f"{m} {rule}" for m in METHODS])
  keys.extend(quoted_keys(EXCEPTIONS))
  keys.extend(quoted_keys(EQUIVALENCE))
  keys.extend(EDGE_KEYS)
  cases = []
  for key in dict.fromkeys(keys):
    method, _, path = key.partition(" ")
    cases.append({"args": [key, method, concrete(path)]})
    cases.append({"args": [key, method.lower(), path + "/extra"]})
  # Requests two rules both match, a literal of one where the other has a :param: the literal and method weights of
  # the score decide these.
  rules = [rule.partition(" ")[2] if " " in rule else rule for rule in table_keys("SESSION_DOOR_RULES")]
  merged: list[str] = []
  for a in rules:
    for b in rules:
      sa, sb = a.split("/"), b.split("/")
      if a == b or len(sa) > len(sb) or ":" not in a + b:
        continue
      if all(x == y or x.startswith(":") or y.startswith(":") for x, y in zip(sa, sb, strict=False)):
        merged.append("/".join(y if y and not y.startswith(":") else x if not x.startswith(":") else "sample-0001" for x, y in zip(sa + sb[len(sa) :], sb, strict=True)))
  for path in dict.fromkeys(merged):
    for method in METHODS:
      cases.append({"args": [f"{method} {path}", method, path]})
  return cases


def other_cases() -> list[dict]:
  rng = random.Random(8)
  operation_ids = table_keys("OPERATION_DOORS")
  pending = table_keys("PENDING_TYPE_DOORS") + table_keys("PENDING_APPROVAL_DOORS") + ["nothing"]
  v1_keys = table_keys("V1_DOORS")
  scopes = [*SCOPES, "nonsense:write", None]
  cases = []
  for i in range(600):
    op = None
    if i % 3:
      op = {
        "id": rng.choice([*operation_ids, "unknown.op"]),
        "kind": rng.choice(["read", "write"]),
        "scope": rng.choice(SCOPES),
        "stage": rng.choice([None, "create_voucher"]),
        "hasMcp": rng.random() < 0.7,
      }
    if i % 2:
      method, _, path = rng.choice(v1_keys).partition(" ")
    else:
      method, path = rng.choice(["GET", "POST", "PATCH"]), "/api/v1/companies/:companyId/unlisted"
    endpoint = {"method": method, "path": path, "scope": rng.choice(scopes), "stageSupported": rng.choice([None, True, False])}
    cases.append({"args": [op, endpoint, rng.choice(pending)]})
  return cases


def preset_exception_cases() -> list[dict]:
  keys = quoted_keys(EXCEPTIONS) + ["POST /api/settings/api-keys", "PATCH /api/settings/api-keys/a/b"]
  cases = []
  for key in keys:
    method, _, path = key.partition(" ")
    for role in ROLES:
      cases.append({"args": [method, concrete(path), role]})
      cases.append({"args": [method.lower(), concrete(path) + "/", role]})
  return cases


def mandate_cases() -> list[dict]:
  rng = random.Random(80)
  pool = [*SCOPES, "nonsense:write", "pending_operations:approve"]
  cases = []
  for _ in range(800):
    key: dict = {"kind": rng.choice(["manual", "oauth", "service_account"]), "scopes": rng.sample(pool, rng.randint(0, 6))}
    access = rng.choice([None, "read", "write"])
    if access is not None:
      key["companyAccess"] = access
    cases.append({"args": [key]})
  cases.append({"args": [{"kind": "manual", "scopes": list(SCOPES)}]})
  cases.append({"args": [{"kind": "oauth", "scopes": list(SCOPES)}]})
  return cases


def tool_failure_cases() -> list[dict]:
  codes = [None, "FORBIDDEN", "VALIDATION_ERROR", "NOT_FOUND", "UNAUTHORIZED", "WRITE_REQUIRED", "COMPANY_ADMIN_REQUIRED", "NO_SUCH_CODE", ""]
  return [{"args": [code, nested, staging]} for code in codes for nested in (False, True) for staging in (False, True)]


def record(export: str, fixture: list[dict], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": fixture}, f)
    path = f.name
  subprocess.run(["node", str(RUN), "parity:tenancy_permission_doors_oracle.ts", export, path, "--out", str(TENANCY / out)], check=True)
  Path(path).unlink()


def main() -> None:
  record("doorsValues", [{"args": []}], "permission_doors_values.expected.json.gz")
  record("sessionDoors", session_cases(), "permission_session_doors.expected.json.gz")
  record("otherDoors", other_cases(), "permission_other_doors.expected.json.gz")
  record("presetException", preset_exception_cases(), "permission_preset_exception.expected.json.gz")
  record("mandate", mandate_cases(), "permission_mandate.expected.json.gz")
  record("toolFailure", tool_failure_cases(), "permission_tool_failure.expected.json.gz")


if __name__ == "__main__":
  main()
