"""Which accounts a payslip or recurring row may name (src/lib/salary/line-account-override.ts, salary.api.11).

Only what the recurring-line commands read so far, ported early by salary.delta.01: the refusal of the run's own tax
accounts. lineAccountOverride and isAllowedOverrideAccount come with salary.api.11.
"""

from api.salary.agi.run_tax_accounts import is_run_computed_tax_account

__all__ = ["RUN_COMPUTED_TAX_ACCOUNT_MESSAGE", "is_run_computed_tax_account"]

RUN_COMPUTED_TAX_ACCOUNT_MESSAGE = (
  "Konto 2710-2739 bokförs av lönekörningen själv. Extra skatteavdrag läggs på den anställda "
  + "(extra skatt: extra_tax_amount eller extra_tax_percentage), så att det kommer med i arbetsgivardeklarationen."
)
