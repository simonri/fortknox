"""Which accounts a payslip or recurring row may name (port of src/lib/salary/line-account-override.ts).

The write doors refuse the run's own tax accounts, 2710-2739. Which row types offer a picker, and the class 7 limit on
pay rows, are the forms' rule alone, as in Accounted: lineAccountOverride and isAllowedOverrideAccount are web only
(apps/web/src/lib/salary/line-account-override.ts).
"""

from api.salary.agi.run_tax_accounts import is_run_computed_tax_account

__all__ = ["RUN_COMPUTED_TAX_ACCOUNT_MESSAGE", "is_run_computed_tax_account"]

RUN_COMPUTED_TAX_ACCOUNT_MESSAGE = (
  "Konto 2710-2739 bokförs av lönekörningen själv. Extra skatteavdrag läggs på den anställda "
  + "(extra skatt: extra_tax_amount eller extra_tax_percentage), så att det kommer med i arbetsgivardeklarationen."
)
