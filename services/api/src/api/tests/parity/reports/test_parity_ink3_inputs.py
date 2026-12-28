"""What a company may enter for the INK3 underlag, and the underlag's sections, against Accounted's TypeScript
(record_reports_ink3_inputs.py)."""

from dataclasses import asdict
from typing import Any, cast

from api.common.zod import ZodValidationError, parse
from api.reports.ink3.field_table import resolve_ink3_field_table
from api.reports.ink3.inputs import Ink3InputsBody, validate_ink3_overrides
from api.reports.ink3.presentation import ink3_sections, ink3_sign_mark
from api.reports.ink3.types import Ink3Field


def ink3_inputs(body: Any) -> dict[str, Any]:
  try:
    read = parse(Ink3InputsBody, body)
  except ZodValidationError as error:
    return {"issues": [[list(issue.path), issue.message] for issue in error.issues]}
  return {"body": read.model_dump(), "problems": validate_ink3_overrides(resolve_ink3_field_table("2026-12-31"), read.field_overrides)}


def ink3_layout() -> dict[str, Any]:
  sections = ink3_sections([cast(Ink3Field, asdict(field)) for field in resolve_ink3_field_table("2026-12-31").fields])
  income = [
    [row["ruta"], row["sign"], row["label"], *(field["code"] if field else None for field in (row["bokforing"], row["skattepliktig"]))]
    for row in sections.pop("income_statement")  # type: ignore[misc]
  ]
  listed = cast(dict[str, list[Ink3Field]], sections)
  return {"income_statement": income, **{name: [[field["code"], ink3_sign_mark(field)] for field in fields] for name, fields in listed.items()}}


def test_the_body_and_the_field_rules(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(ink3_inputs, parity_fixture("reports/ink3_inputs.expected.json.gz"))


def test_the_sections_of_the_blanketter(parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(ink3_layout, parity_fixture("reports/ink3_layout.expected.json.gz"))
