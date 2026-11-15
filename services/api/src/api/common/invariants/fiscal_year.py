"""Four-digit räkenskapsår key (port of lib/invariants/fiscal-year.ts, ported early by platform.api.02)."""

from api.common.js_json import js_number
from api.common.zod import compile_js_regex

FISCAL_YEAR_RE = r"^\d{4}$"
FISCAL_YEAR_MESSAGE = "Nyckel måste vara ett fyrsiffrigt år"
FISCAL_YEAR_MIN = 1900
FISCAL_YEAR_MAX = 2200
_FISCAL_YEAR = compile_js_regex(FISCAL_YEAR_RE)


def is_fiscal_year(raw: str | float | None) -> bool:
  if raw is None:
    return False
  s = js_number(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else str(raw)
  if not _FISCAL_YEAR.search(s):
    return False
  return FISCAL_YEAR_MIN <= int(s) <= FISCAL_YEAR_MAX
