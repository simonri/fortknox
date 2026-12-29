"""Golden parity of the corporate request schemas, vocabularies and formation rules (corporate.api.01 part 1; recorded by
docs/port/tools/parity/record_corporate_api01.py). The operations' own inputs live in api.agent until agent ports them."""

import re
from decimal import Decimal
from types import ModuleType
from typing import Any

from api.agent import bolaget_capital_inputs, bolaget_inputs, corporate_meetings_inputs
from api.common.zod import safe_parse, zod_output
from api.corporate import beneficial_owners, types
from api.corporate.capital import filing_year
from api.corporate.capital import schemas as capital_schemas
from api.corporate.capital import types as capital_types
from api.corporate.commitments import schemas as commitment_schemas
from api.corporate.commitments import types as commitment_types
from api.corporate.formation import answers, constants, fiscal_year, rules
from api.corporate.formation.documents.catalog import FORMATION_CATALOG
from api.corporate.meetings import types as meeting_types
from api.corporate.owner_tax import k10_parameters
from api.corporate.owner_tax import schemas as owner_tax_schemas
from api.corporate.owner_tax import types as owner_tax_types
from api.tests.parity.conftest import load_parity, parity_diff

SCHEMA_MODULES: tuple[ModuleType, ...] = (
  bolaget_inputs,
  bolaget_capital_inputs,
  corporate_meetings_inputs,
  capital_schemas,
  owner_tax_schemas,
  commitment_schemas,
  answers,
)
CALLS: dict[str, ModuleType] = {
  "capital": capital_types,
  "owner_tax": owner_tax_types,
  "meetings": meeting_types,
  "commitments": commitment_types,
  "filing_year": filing_year,
  "k10": k10_parameters,
  "fiscal_year": fiscal_year,
  "rules": rules,
}


def _doubles(value: Any) -> Any:
  """A recorded body as JSON.parse gives it."""
  if isinstance(value, dict):
    return {key: _doubles(item) for key, item in value.items()}
  if isinstance(value, list):
    return [_doubles(item) for item in value]
  return float(value) if isinstance(value, Decimal) else value


def _snake(name: str) -> str:
  return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _plain(value: Any) -> Any:
  """Tuples as the lists they were, a frozen dataclass as its object, a double as the Decimal it prints."""
  if hasattr(value, "__dataclass_fields__"):
    return {name: _plain(getattr(value, name)) for name in value.__dataclass_fields__}
  if isinstance(value, dict):
    return {key: _plain(item) for key, item in value.items()}
  if isinstance(value, list | tuple):
    return [_plain(item) for item in value]
  return Decimal(repr(value)) if isinstance(value, float) else value


def test_what_each_request_schema_answers_a_body_with() -> None:
  failures: list[str] = []
  cases = load_parity("corporate/schemas.expected.json.gz").cases
  assert sum("data" in case.result for case in cases) > 5000
  for index, case in enumerate(cases):
    name, body = case.args
    schema = next(getattr(module, name) for module in SCHEMA_MODULES if hasattr(module, name))
    parsed = safe_parse(schema, _doubles(body))
    if parsed.success:
      answer: Any = {"data": _plain(zod_output(parsed.data))}
    else:
      assert parsed.error
      answer = {"issues": [{"code": issue.code, "path": list(issue.path), "message": issue.message} for issue in parsed.error.issues]}
    failures += parity_diff(answer, case.result, f"case {index} {name} {str(body)[:150]}")
  report = "\n".join(failures[:30])
  assert not failures, f"{len(failures)} differences\n{report}"


def test_the_vocabularies() -> None:
  recorded = load_parity("corporate/vocabulary.expected.json.gz").cases[0].result
  modules = {
    "types": types,
    "capital": capital_types,
    "owner_tax": owner_tax_types,
    "meetings": meeting_types,
    "commitments": commitment_types,
    "k10": k10_parameters,
    "beneficial_owners": beneficial_owners,
    "answers": answers,
    "rules": rules,
    "constants": constants,
  }
  for key, module in modules.items():
    assert recorded[key]
    for name, value in recorded[key].items():
      assert not parity_diff(_plain(getattr(module, name)), value, f"{key}.{name}")
  assert owner_tax_types.LOAN_ACCOUNT_RE == recorded["loan_account_pattern"]
  assert [{"slug": e.slug, "titleKey": e.title_key, "formats": list(e.formats)} for e in FORMATION_CATALOG] == recorded["catalog"]


def test_the_functions_beside_the_vocabularies() -> None:
  for case in load_parity("corporate/calls.expected.json.gz").cases:
    module, name, args = case.args
    answer = getattr(CALLS[module], _snake(name))(*args)
    assert not parity_diff(_plain(answer), case.result, f"{module}.{name}{args}")


def test_the_formation_rules() -> None:
  for case in load_parity("corporate/formation_rules.expected.json.gz").cases:
    a = answers.parse_answers(_doubles(case.args[0]))
    answer = {
      "issues": rules.check_answers(a),
      "owners": rules.beneficial_owners(a),
      "quota": answers.quota_value(a),
      "name": answers.primary_name(a),
      "founders": [p["id"] for p in answers.founders(a)],
      "board": [p["id"] for p in answers.board_members(a)],
      "deputies": [p["id"] for p in answers.deputies(a)],
      "documents": [entry.slug for entry in FORMATION_CATALOG if entry.available(a)],
    }
    assert not parity_diff(_plain(answer), case.result, str(case.args[0])[:300])
