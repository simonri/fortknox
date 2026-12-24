"""The accounts a salary run books its own tax and avgifter on: 2710-2739 (port of
src/lib/salary/agi/run-tax-accounts.ts, ported early by salary.delta.01).

The booking credits personalskatt and the avgifter from the run's own numbers, the ones the AGI declares. A payslip or
recurring row on one of these accounts books a tax liability the AGI does not declare. Extra withholding the employee
asks for is extra skatt on the employee (api.salary.extra_tax).
"""

import re


def is_run_computed_tax_account(account: str) -> bool:
  return re.fullmatch(r"27[1-3][0-9]", account) is not None
