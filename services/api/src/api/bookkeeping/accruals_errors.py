"""Typed domain errors for the periodisering (accrual schedule) service (port of lib/bookkeeping/accruals/errors.ts,
ported early by bookkeeping.api.01).

Each class carries a stable `code` so routes dispatch on the code instead of matching Swedish prose. The Swedish
messages are user-facing and unchanged from the TS.
"""

from typing import Any, Final, Literal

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


ACCRUAL_REPLAN_INVALID: Final = "ACCRUAL_REPLAN_INVALID"

# Why a re-plan of the months not yet posted was refused (details.reason).
type AccrualReplanRefusal = Literal[
  "accrued_cost",
  "accrued_income",
  "nothing_pending",
  "end_before_posted",
  "end_before_start",
  "no_month_left",
  "cancelled_months",
  "no_change",
  "amount_too_small",
]

_REPLAN_REFUSAL_SV: Final[dict[AccrualReplanRefusal, str]] = {
  "accrued_cost": (
    "En upplupen kostnad bokas på varje månads sista dag före fakturan och planeras inte om. Kreditera fakturan och registrera om den för en annan period."
  ),
  "accrued_income": (
    "En upplupen intäkt bokas på varje månads sista dag före fakturan och planeras inte om. Kreditera fakturan och skapa en ny för en annan period."
  ),
  "nothing_pending": "Alla månader är redan bokförda, så det finns inget kvar att planera om.",
  "end_before_posted": "Det nya slutdatumet ligger före en månad som redan är bokförd.",
  "end_before_start": "Slutdatumet ligger före periodens start.",
  "no_month_left": "Det nya slutdatumet lämnar ingen obokförd månad att fördela det återstående på.",
  "cancelled_months": "Periodiseringen håller på att avslutas genom en kreditering och kan inte planeras om.",
  "no_change": "Inget ändras: välj ett annat slutdatum eller en annan bokföringsdag.",
  "amount_too_small": "Det som återstår är för litet för att fördelas över så många månader.",
}


class AccrualReplanInvalidError(Exception):
  code = ACCRUAL_REPLAN_INVALID
  name = "AccrualReplanInvalidError"

  def __init__(self, reason: AccrualReplanRefusal) -> None:
    super().__init__(_REPLAN_REFUSAL_SV[reason])
    self.reason = reason


type AccrualError = AccrualScheduleNotFoundError | AccrualScheduleNotActiveError | AccrualNothingToDissolveError | AccrualReplanInvalidError


def is_accrual_error(err: Any) -> bool:
  return isinstance(err, AccrualScheduleNotFoundError | AccrualScheduleNotActiveError | AccrualNothingToDissolveError | AccrualReplanInvalidError)
