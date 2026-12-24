"""How a company books the semesterlöneskuld (company_settings.salary_vacation_liability_method), port of
src/lib/salary/vacation-liability-method.ts (ported early by salary.delta.03).

- 'accrual' (the default): every salary run accrues on 2920/2940 and the semesterårsavslut trues the balance up.
- 'remeasure': every salary run books the difference between the computed liability and the booked balance, so 2920/2940
  carry the liability as it stands.

A run takes the method it is calculated under: the calculation freezes it into calculation_params, only under
'remeasure', so an accrual run's snapshot keeps its shape.
"""

from collections.abc import Mapping
from typing import Any, Literal

type VacationLiabilityMethod = Literal["accrual", "remeasure"]

VACATION_LIABILITY_METHODS: tuple[VacationLiabilityMethod, ...] = ("accrual", "remeasure")

# The calculation_params key a run calculated under 'remeasure' carries.
VACATION_LIABILITY_METHOD_PARAM = "salary_vacation_liability_method"


def vacation_liability_method_from(value: Any) -> VacationLiabilityMethod:
  """The stored value read defensively: anything else is the default."""
  return "remeasure" if value == "remeasure" else "accrual"


def run_remeasures_vacation_liability(calculation_params: Mapping[str, Any] | None) -> bool:
  return calculation_params is not None and calculation_params.get(VACATION_LIABILITY_METHOD_PARAM) == "remeasure"
