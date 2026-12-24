"""Fora uppmärkning (port of src/lib/salary/fora/markup.ts): the FOK code an employee is reported to Fora under and the
date it applies from (employees.fora_fok_id and fora_fok_start_date).

Since 2024-01-01 employees covered by Avtalspension SAF-LO (usually arbetare) are marked up with a FOK code and a start
date, and their pay is reported to Fora every month (Fora's file specification v1.37, section 2). The rules are checked on
the row as it would be stored, on every door, and backed by CHECK constraints: the code is 'FOK' plus six digits, the code
and its start date are set together or not at all, and only employment_type 'employee' carries a code.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from api.common.zod import compile_js_regex, js_trim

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


def _field(row: Any, key: str) -> Any:
  """A row dict's key, or a request model's attribute (the request schemas validate themselves)."""
  return row.get(key) if isinstance(row, Mapping) else getattr(row, key, None)


def normalize_fora_fok_id(value: str | None) -> str | None:
  """Upper-cases and trims a typed code ("fok306834 " is FOK306834); empty is None."""
  return js_trim(value or "").upper() or None


def touches_fora_markup(patch: Mapping[str, Any]) -> bool:
  """True when the update names a key the markup rules read."""
  return "fora_fok_id" in patch or "fora_fok_start_date" in patch or "employment_type" in patch


def validate_fora_markup(row: Any) -> list[ForaMarkupIssue]:
  """The code with its start date, in the right shape, and only on employment_type 'employee' (an absent type is
  one: it defaults to 'employee' on create)."""
  issues: list[ForaMarkupIssue] = []
  fok_id = _field(row, "fora_fok_id")
  start = _field(row, "fora_fok_start_date")
  if fok_id is not None and (not isinstance(fok_id, str) or not _FOK_ID.search(fok_id)):
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_FORMAT))
  if fok_id is not None and start is None:
    issues.append(ForaMarkupIssue("fora_fok_start_date", FORA_FOK_START_REQUIRED))
  if fok_id is None and start is not None:
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_ID_REQUIRED))
  employment_type = _field(row, "employment_type")
  if fok_id is not None and (employment_type if employment_type is not None else "employee") != "employee":
    issues.append(ForaMarkupIssue("fora_fok_id", FORA_FOK_EMPLOYEE_ONLY))
  return issues
