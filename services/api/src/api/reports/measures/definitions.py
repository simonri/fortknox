"""Every measure, in the order the list answers them (port of src/lib/measures/definitions.ts, whose definitions are in balances.py,
income.py, vat.py and registers.py).

Each measure delegates its value to the report a person sees and says which figure of that report it equals (`equals`);
tests/reports/test_measures_parity.py holds every measure to it. No figure is computed that the report does not compute: a
measure picks the report's figure, names its parts, and refuses when the report cannot be read. Accounts are reached through
account roles or through the report's own account selection, never spelled."""

from api.reports.measures.balances import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, BANK_BALANCE, LIQUID_FUNDS
from api.reports.measures.income import NET_REVENUE, OPERATING_EXPENSES, RESULT_TO_DATE
from api.reports.measures.registers import UNPAID_CUSTOMER_INVOICES, UNPAID_SUPPLIER_INVOICES
from api.reports.measures.types import AnyMeasureDefinition
from api.reports.measures.vat import VAT_PAYABLE

MEASURE_DEFINITIONS: tuple[AnyMeasureDefinition, ...] = (
  VAT_PAYABLE,
  ACCOUNTS_RECEIVABLE,
  ACCOUNTS_PAYABLE,
  BANK_BALANCE,
  LIQUID_FUNDS,
  RESULT_TO_DATE,
  NET_REVENUE,
  OPERATING_EXPENSES,
  UNPAID_CUSTOMER_INVOICES,
  UNPAID_SUPPLIER_INVOICES,
)
