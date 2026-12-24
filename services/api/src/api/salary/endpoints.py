"""The salary module's routes (PLAN 4.9: Accounted's /api/salary/** and /api/payslip/** minus the /api prefix).
Importing the route files registers them on the module's one router."""

from api.salary import (
  declaration_endpoints,  # noqa: F401 - registers the AGI XML download
  document_endpoints,  # noqa: F401 - registers the underlag and payslip PDFs and the payslip send
  employee_endpoints,  # noqa: F401 - registers the employee and absence routes
  fora_endpoints,  # noqa: F401 - registers the Fora monthly report
  payment_endpoints,  # noqa: F401 - registers the payment-file, bank-list, payment-account and pay-via-bank routes
  premium_rule_endpoints,  # noqa: F401 - registers the shift premium rules
  register_endpoints,  # noqa: F401 - registers the benefit, recurring-line, opening-balance and worked-hours routes
  run_booking_endpoints,  # noqa: F401 - registers the correct, book, preview and calculate routes
  run_endpoints,  # noqa: F401 - registers the salary-run routes
  run_lifecycle_endpoints,  # noqa: F401 - registers the approve route
  run_list_endpoints,  # noqa: F401 - registers the salary-run list and one-click create
  tax_table_endpoints,  # noqa: F401 - registers the kommuner, lookup and status tax-table routes
  vacation_liability_endpoints,  # noqa: F401 - registers the semesterlöneskuld reconcile and method routes
)
from api.salary.router import router

__all__ = ["router"]
