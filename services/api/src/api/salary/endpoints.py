"""The salary module's routes (PLAN 4.9: Accounted's /api/salary/** and /api/payslip/** minus the /api prefix).
Importing the route files registers them on the module's one router."""

from api.salary import (
  declaration_endpoints,  # noqa: F401 - registers the KU10 and AGI XML downloads
  document_endpoints,  # noqa: F401 - registers the underlag and payslip PDFs and the payslip send
  employee_endpoints,  # noqa: F401 - registers the employee and payroll-config routes
  payment_endpoints,  # noqa: F401 - registers the payment-file and bank-list routes
  register_endpoints,  # noqa: F401 - registers the benefit, recurring-line, opening-balance and worked-hours routes
  run_booking_endpoints,  # noqa: F401 - registers the correct, book, preview and calculate routes
  run_endpoints,  # noqa: F401 - registers the salary-run routes
  run_lifecycle_endpoints,  # noqa: F401 - registers the approve route
  run_list_endpoints,  # noqa: F401 - registers the salary-run list and one-click create
  tax_table_endpoints,  # noqa: F401 - registers the kommuner, lookup and status tax-table routes
)
from api.salary.router import router

__all__ = ["router"]
