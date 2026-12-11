"""Fora uppmärkning: the FOK code an employee is reported to Fora under (lib/salary/fora/markup.ts, salary.api.11).

Typed stub: only what lib/api/schemas.ts reads at the f55bc8614 pin, ported early by platform.delta.03
(stubs/platform.csv).
"""

from dataclasses import dataclass
from typing import Any

from api.common.zod import compile_js_regex

# JS regex source, matched with api.common.zod.compile_js_regex.
FORA_FOK_ID_PATTERN = r"^FOK\d{6}$"
FORA_FOK_ID_FORMAT = "Fora-koden ska vara FOK följt av sex siffror, t.ex. FOK306834 (koden finns på Foras Mina sidor)"
FORA_FOK_START_REQUIRED = "Ange från vilket datum Fora-koden gäller"
FORA_FOK_ID_REQUIRED = "Ange Fora-koden (FOK följt av sex siffror) som startdatumet gäller"
FORA_FOK_EMPLOYEE_ONLY = "Fora-kod kan bara anges för anställda: ägare och styrelseledamöter märks inte upp hos Fora. Ta bort koden först"

_FOK_ID = compile_js_regex(FORA_FOK_ID_PATTERN)


@dataclass(frozen=True, slots=True)
class ForaMarkupIssue:
  field: str
  message: str


def validate_fora_markup(row: Any) -> list[ForaMarkupIssue]:
  """The code with its start date, in the right shape, and only on employment_type 'employee' (an absent type is
  one: it defaults to 'employee' on create)."""
  issues: list[ForaMarkupIssue] = []
  fok_id = getattr(row, "fora_fok_id", None)
  start = getattr(row, "fora_fok_start_date", None)
  if fok_id is not None and (not isinstance(fok_id, str) or not _FOK_ID.search(fok_id)):
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_FORMAT))
  if fok_id is not None and start is None:
    issues.append(ForaMarkupIssue("fora_fok_start_date", FORA_FOK_START_REQUIRED))
  if fok_id is None and start is not None:
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_REQUIRED))
  employment_type = getattr(row, "employment_type", None)
  if fok_id is not None and (employment_type if employment_type is not None else "employee") != "employee":
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_EMPLOYEE_ONLY))
  return issues
