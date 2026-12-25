"""Golden parity of the salary.api.10 outputs (recorded by docs/port/tools/parity/record_salary_api10.py): the v1
worked-days request contract (success, the parsed data as JSON text, and every issue's code, path and message, in order)."""

from collections.abc import Callable
from typing import Any

from api.common.js_json import js_stringify, json_parse
from api.common.zod import safe_parse, zod_output
from api.salary import worked_days
from api.tests.parity.conftest import ParityFixture


def _api_worked_days_issues(name: str, body: str) -> dict[str, Any]:
  result = safe_parse(getattr(worked_days, name), json_parse(body))
  if result.success:
    return {"success": True, "data": js_stringify(zod_output(result.data)), "issues": []}
  assert result.error is not None
  return {"success": False, "data": None, "issues": [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]}


def test_api_worked_days_schemas(parity_fixture: Callable[[str], ParityFixture], assert_parity: Callable[..., None]) -> None:
  fixture = parity_fixture("salary/api_worked_days_schemas.expected.json.gz")
  assert sum(1 for case in fixture.cases if case.result["success"]) >= 10
  assert_parity(_api_worked_days_issues, fixture)
