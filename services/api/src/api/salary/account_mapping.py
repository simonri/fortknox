"""BAS accounts for payslip line types and the salary verifikat (port of src/lib/salary/account-mapping.ts, ported early
by salary.api.01). Account numbers are strings."""

TAX_FREE_REIMBURSEMENT_TYPES = ("expense_reimbursement", "traktamente_taxfree", "mileage_taxfree")


def is_tax_free_reimbursement_type(item_type: str) -> bool:
  return item_type in TAX_FREE_REIMBURSEMENT_TYPES


LINE_ITEM_ACCOUNTS: dict[str, str] = {
  "monthly_salary": "7210",
  "hourly_salary": "7210",
  "overtime": "7210",
  "overtime_50": "7210",
  "overtime_100": "7210",
  "ob_weekday_evening": "7210",
  "ob_weekend": "7210",
  "ob_night": "7210",
  "ob_holiday": "7210",
  "bonus": "7210",
  "commission": "7210",
  "gross_deduction_pension": "7218",
  "gross_deduction_other": "7210",
  "benefit_car": "7385",
  "benefit_housing": "7381",
  "benefit_meals": "7382",
  "benefit_wellness": "7699",
  "benefit_bike": "7388",
  "benefit_other": "7389",
  "sick_karens": "7281",
  "sick_day2_14": "7281",
  "sick_day15_plus": "7281",
  "vab": "7210",
  "parental_leave": "7210",
  "unpaid_leave": "7210",
  "vacation": "7285",
  "semesterersattning": "7285",
  "traktamente_taxfree": "7321",
  "traktamente_taxable": "7322",
  "mileage_taxfree": "7331",
  "mileage_taxable": "7332",
  "expense_reimbursement": "2820",
  "net_deduction_advance": "1613",
  "net_deduction_union": "2794",
  "net_deduction_benefit_payment": "7385",
  "net_deduction_other": "2799",
  "oresavrundning": "3740",
  "correction": "7210",
  "other": "7210",
}


def get_line_item_account(item_type: str, employment_type: str = "employee") -> str:
  """The line type's account; a company owner books 7220/7282/7286 for 7210/7281/7285, a board member 7240."""
  base = LINE_ITEM_ACCOUNTS.get(item_type)
  if employment_type == "company_owner":
    if base == "7210":
      return "7220"
    if base == "7281":
      return "7282"
    if base == "7285":
      return "7286"
  if employment_type == "board_member" and base == "7210":
    return "7240"
  return base  # type: ignore[return-value]


SALARY_ACCOUNTS = {
  "SALARY_EMPLOYEE": "7210",
  "SALARY_OWNER": "7220",
  "SALARY_BOARD": "7240",
  "SICK_PAY": "7281",
  "VACATION_PAY": "7285",
  "TAX_WITHHELD": "2710",
  "AVGIFTER_EXPENSE": "7510",
  "AVGIFTER_LIABILITY": "2731",
  "ORESUTJAMNING": "3740",
  "VACATION_ACCRUAL_EXPENSE": "7290",
  "VACATION_ACCRUAL_LIABILITY": "2920",
  "VACATION_AVGIFTER_EXPENSE": "7519",
  "VACATION_AVGIFTER_LIABILITY": "2940",
  "PENSION_EXPENSE": "7410",
  "PENSION_LIABILITY": "2740",
  "SLP_EXPENSE": "7533",
  "SLP_LIABILITY": "2514",
}
