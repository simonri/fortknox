"""Golden parity of the årsredovisning workflow's request schemas and the taxonomy entry points (recorded by
docs/port/tools/parity/record_closing_api03_workflow.py)."""

from dataclasses import asdict
from decimal import Decimal
from typing import Any

from api.annual_report import schemas
from api.annual_report.ixbrl.entry_points import get_entry_point, resolve_entry_point
from api.common.zod import safe_parse, zod_output
from api.tests.parity.closing.test_parity_closing_api02 import _branded, _snake
from api.tests.parity.conftest import Throws, load_parity, parity_diff


def _doubles(value: Any) -> Any:
  """A recorded body as JSON.parse gives it."""
  if isinstance(value, dict):
    return {key: _doubles(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_doubles(item) for item in value]
  return float(value) if isinstance(value, Decimal) else value


def test_what_each_request_schema_answers_a_body_with() -> None:
  failures: list[str] = []
  cases = load_parity("closing/workflow_schemas.expected.json.gz").cases
  assert sum("data" in case.result for case in cases) > 300
  for index, case in enumerate(cases):
    name, body = case.args
    parsed = safe_parse(getattr(schemas, f"{name}Schema"), _doubles(body))
    if parsed.success:
      answer: Any = {"data": zod_output(parsed.data)}
    else:
      assert parsed.error
      answer = {"issues": [{"code": issue.code, "path": list(issue.path), "message": issue.message} for issue in parsed.error.issues]}
    failures += parity_diff(answer, case.result, f"case {index} {name} {str(body)[:150]}")
  report = "\n".join(failures[:30])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_the_taxonomy_entry_points() -> None:
  cases = load_parity("closing/entry_points.expected.json.gz").cases
  for case in cases:
    call, given, k3_enabled = case.args
    try:
      found = asdict(get_entry_point(given) if call == "get" else resolve_entry_point(given, k3_enabled=k3_enabled))
    except ValueError as error:
      assert isinstance(case.result, Throws)
      assert str(error) == _branded(case.result.message)
      continue
    expected = {key: value for key, value in case.result.items() if key != "namespaces"}
    expected = {**_snake(expected), "namespaces": case.result["namespaces"], "schema_refs": tuple(case.result["schemaRefs"])}
    expected["antal_anstallda"] = expected.pop("units")["antal_anstallda"]
    assert found == expected
