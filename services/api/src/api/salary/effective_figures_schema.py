"""Wire schema of effective_row (api.salary.effective_figures) for the v1 payslip-shaped reads: one definition, so the
OpenAPI field list cannot drift from what the helper returns (port of src/lib/salary/effective-figures-schema.ts)."""

from pydantic import BaseModel, ConfigDict


class EffectiveFiguresSchema(BaseModel):
  model_config = ConfigDict(
    from_attributes=True,
    json_schema_extra={
      "description": "The figures the booking, the AGI and the bank file use once the review overrides apply: tax = the tax override when set; "
      + "extra_tax_withheld = the employee-requested förhöjt skatteavdrag inside that tax, 0 under a tax override; net moves by the same amount; "
      + "avgifter = the avgifter override when set, except for an F-skatt payee (no avgifter underlag, the override is ignored); "
      + "employer_cost = gross + avgifter + vacation accrual and its avgifter."
    },
  )

  gross_salary: float
  tax_withheld: float
  extra_tax_withheld: float
  net_salary: float
  avgifter_amount: float
  vacation_accrual: float
  employer_cost: float
  tax_overridden: bool
  avgifter_overridden: bool
