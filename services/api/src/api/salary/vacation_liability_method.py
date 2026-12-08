"""How a company books the semesterlöneskuld (company_settings.salary_vacation_liability_method), from
lib/salary/vacation-liability-method.ts (salary.api.13).

Typed stub, ported early by platform.delta.08 for src/types/index.ts (CompanySettings); the owner ports the
rest of the file.
"""

from typing import Literal

type VacationLiabilityMethod = Literal["accrual", "remeasure"]
