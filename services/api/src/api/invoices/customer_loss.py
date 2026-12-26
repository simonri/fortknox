"""The kundförlust decisions on a customer invoice (port of src/lib/customer-loss/), one import for the route and the tests:
customer_loss_state reads what a decision rests on, customer_loss_amounts and customer_loss_eligibility plan it,
customer_loss_doubtful and customer_loss_confirmed book it.

Stubs (PLAN 4.10) for part 2 of invoicing.api.20: recovered.ts and view.ts.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub
from api.invoices.customer_loss_amounts import RecoveryPlan as RecoveryPlan
from api.invoices.customer_loss_amounts import recovery_lines as recovery_lines
from api.invoices.customer_loss_confirmed import ConfirmedPlan as ConfirmedPlan
from api.invoices.customer_loss_confirmed import plan_confirmed as plan_confirmed
from api.invoices.customer_loss_confirmed import record_confirmed_loss as record_confirmed_loss
from api.invoices.customer_loss_eligibility import customer_loss_menu_visible as customer_loss_menu_visible
from api.invoices.customer_loss_eligibility import open_claim_refusal as open_claim_refusal
from api.invoices.customer_loss_state import CustomerLossState as CustomerLossState
from api.invoices.customer_loss_state import load_customer_loss_state as load_customer_loss_state
from api.invoices.customer_loss_write_off import record_invoice_write_off as record_invoice_write_off


@dataclass(frozen=True, slots=True)
class RecoveryRefused:
  """planRecovery's `{ ok: false, left }`: more than the claim has left."""

  left: Decimal


def plan_recovery(confirmed: Mapping[str, Any], state: CustomerLossState, received_amount: Decimal) -> RecoveryPlan | RecoveryRefused:
  """What a recovery of `received_amount` books on the written-off claim, or what is left of it."""
  raise PortStub("src/lib/customer-loss/recovered.ts:planRecovery")


async def record_recovered_loss(session: AsyncSession, company_id: Any, user_id: Any, params: dict[str, Any]) -> dict[str, Any]:
  """recordRecoveredLoss({invoiceId, entryDate, reason, decidedBy, amount, paymentAccount}): a CustomerLossOutcome."""
  raise PortStub("src/lib/customer-loss/recovered.ts:recordRecoveredLoss")


def build_customer_loss_view(state: CustomerLossState, *, enabled: bool, today: str) -> dict[str, Any]:
  """buildCustomerLossView: what the invoice page shows and offers for the invoice's kundförlust decisions."""
  raise PortStub("src/lib/customer-loss/view.ts:buildCustomerLossView")
