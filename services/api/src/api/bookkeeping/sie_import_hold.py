"""A fiscal year an SIE import, or the undo of one, still holds (fiscal_periods.import_hold) is not locked or closed.
One refusal for every path that would: lock_period, close_period and klarmarkera in period_service, the year-end
readiness check, and MCP staging (port of lib/core/bookkeeping/sie-import-hold.ts, whole; ported early by
bookkeeping.delta.03 for the lock route).
"""

import re
from collections.abc import Mapping
from typing import Any, Literal

from api.common.js_error import error_with
from api.common.user_facing import user_facing

# Structured code for locking or closing a year an SIE import still holds.
PERIOD_HAS_UNFINISHED_SIE_IMPORT = "PERIOD_HAS_UNFINISHED_SIE_IMPORT"

_SIE_HOLD_WORDING = {
  "lock": {"refused": "låsas", "retry": "Lås året"},
  "close": {"refused": "stängas", "retry": "Stäng året"},
  "mark_closed": {"refused": "markeras som avslutat", "retry": "Markera året som avslutat"},
  "year_end": {"refused": "stängas med bokslut", "retry": "Gör bokslutet"},
}

type SieHoldAction = Literal["lock", "close", "mark_closed", "year_end"]

_SIE_HOLD_DB_MESSAGE = re.compile(r"SIE import is unfinished", re.I)


def unfinished_sie_import_message(period_name: str, action: SieHoldAction) -> str:
  """The Swedish refusal: which year, why, and the buttons that get it going."""
  wording = _SIE_HOLD_WORDING[action]
  return (
    f"Räkenskapsåret {period_name} kan inte {wording['refused']} medan en SIE-import för året inte är klar. "
    + "Öppna importen via Visa import överst på sidan och tryck Fortsätt, eller Ångra import om du vill börja om. "
    + f"{wording['retry']} när importen är klar eller ångrad."
  )


def _unfinished_sie_import_error(period_name: str, action: SieHoldAction, import_id: str | None) -> Exception:
  error = error_with(
    unfinished_sie_import_message(period_name, action),
    code=PERIOD_HAS_UNFINISHED_SIE_IMPORT,
    remediation={
      "description": (
        "An SIE import, or the undo of one, still holds this fiscal year (fiscal_periods.import_hold). Read its state "
        + "with gnubok_sie_import_status; resuming or undoing it is the user's decision. Retry once it is completed or "
        + "undone. Never lock first: a lock stops the import's own writes."
      ),
      "tool": "gnubok_sie_import_status",
      **({"args": {"import_id": import_id}} if import_id else {}),
    },
  )
  return user_facing(error, PERIOD_HAS_UNFINISHED_SIE_IMPORT)


def assert_no_unfinished_sie_import(period: Mapping[str, Any], action: SieHoldAction) -> None:
  """Refuse to lock or close a fiscal year that an SIE import, or the undo of one, still holds (import_hold, set when
  the run starts and cleared when it is completed, undone or failed). The database guard (guard_sie_period_hold)
  refuses the transition too, but in English and without a code; this is the same predicate, read from the row the
  caller already has, so the refusal names the year and the way out before anything is written."""
  import_hold = period.get("import_hold")
  if import_hold:
    raise _unfinished_sie_import_error(period["name"], action, str(import_hold))


def sie_hold_refusal(message: str | None, period_name: str, action: SieHoldAction) -> Exception | None:
  """The database guard's own refusal, for a run that took the hold between the caller's read and its update:
  answered exactly like the pre-check."""
  if not message or not _SIE_HOLD_DB_MESSAGE.search(message):
    return None
  return _unfinished_sie_import_error(period_name, action, None)
