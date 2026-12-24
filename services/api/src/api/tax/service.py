"""Tax services. Stubs for the parts other modules need before tax is ported (PLAN 4.10)."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.tax.agi_filed import AGI_RECEIPT_STATUSES as AGI_RECEIPT_STATUSES
from api.tax.agi_payable_declaration import read_agi_payment_period_conflict as read_agi_payment_period_conflict
from api.tax.deadline_config import get_agi_payment_due_date as get_agi_payment_due_date
from api.tax.expense_warnings import suggest_category as suggest_category
from api.tax.ku_signal import DIVIDEND_ACCOUNT as DIVIDEND_ACCOUNT
from api.tax.ku_signal import OWNER_LOAN_ACCOUNTS as OWNER_LOAN_ACCOUNTS
from api.tax.ku_signal import is_owner_loan_interest_account as is_owner_loan_interest_account
from api.tax.ku_signal import ku_signal_triggers as ku_signal_triggers
from api.tax.swedish_holidays import is_swedish_holiday_iso as is_swedish_holiday_iso


async def skattekonto_shape_accounts(session: AsyncSession, company_id: UUID) -> list[str]:
  """The `skattekonto_shape_accounts(p_company_id)` RPC (db_objects: tax, python_service): the accounts the VAT functions
  treat as the skattekonto when they recognise a pure 26xx movement against it: 1630, plus 2012 for an enskild firma.
  Stub (PLAN 4.10) for bookkeeping.tests.07 (tests/pg/voucher-vat-impact-shapes)."""
  raise PortStub("function:skattekonto_shape_accounts")
