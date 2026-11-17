"""Typed domain errors for the periodisering (accrual schedule) service (port of lib/bookkeeping/accruals/errors.ts,
ported early by bookkeeping.api.01).

Each class carries a stable `code` so routes dispatch on the code instead of matching Swedish prose. The Swedish
messages are user-facing and unchanged from the TS.
"""

from typing import Any, Final

ACCRUAL_SCHEDULE_NOT_FOUND: Final = "ACCRUAL_SCHEDULE_NOT_FOUND"
ACCRUAL_SCHEDULE_NOT_ACTIVE: Final = "ACCRUAL_SCHEDULE_NOT_ACTIVE"
ACCRUAL_NOTHING_TO_DISSOLVE: Final = "ACCRUAL_NOTHING_TO_DISSOLVE"


class AccrualScheduleNotFoundError(Exception):
  code = ACCRUAL_SCHEDULE_NOT_FOUND
  name = "AccrualScheduleNotFoundError"

  def __init__(self) -> None:
    super().__init__("Periodiseringen hittades inte")


class AccrualScheduleNotActiveError(Exception):
  code = ACCRUAL_SCHEDULE_NOT_ACTIVE
  name = "AccrualScheduleNotActiveError"

  def __init__(self, current_status: str) -> None:
    super().__init__("Periodiseringen är inte aktiv")
    self.current_status = current_status


class AccrualNothingToDissolveError(Exception):
  code = ACCRUAL_NOTHING_TO_DISSOLVE
  name = "AccrualNothingToDissolveError"

  def __init__(self) -> None:
    super().__init__("Det finns inget kvar att lösa upp")


type AccrualError = AccrualScheduleNotFoundError | AccrualScheduleNotActiveError | AccrualNothingToDissolveError


def is_accrual_error(err: Any) -> bool:
  return isinstance(err, AccrualScheduleNotFoundError | AccrualScheduleNotActiveError | AccrualNothingToDissolveError)
