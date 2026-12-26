"""The kundförlust decisions on a customer invoice (port of src/lib/customer-loss/), one import for the route and the tests:
customer_loss_state reads what a decision rests on, customer_loss_amounts and customer_loss_eligibility plan it,
customer_loss_doubtful, customer_loss_confirmed and customer_loss_recovered book it, customer_loss_view shows it.
"""

from api.invoices.customer_loss_amounts import RecoveryPlan as RecoveryPlan
from api.invoices.customer_loss_amounts import recovery_lines as recovery_lines
from api.invoices.customer_loss_confirmed import ConfirmedPlan as ConfirmedPlan
from api.invoices.customer_loss_confirmed import plan_confirmed as plan_confirmed
from api.invoices.customer_loss_confirmed import record_confirmed_loss as record_confirmed_loss
from api.invoices.customer_loss_eligibility import customer_loss_menu_visible as customer_loss_menu_visible
from api.invoices.customer_loss_eligibility import open_claim_refusal as open_claim_refusal
from api.invoices.customer_loss_recovered import RecoveryRefused as RecoveryRefused
from api.invoices.customer_loss_recovered import plan_recovery as plan_recovery
from api.invoices.customer_loss_recovered import record_recovered_loss as record_recovered_loss
from api.invoices.customer_loss_state import CustomerLossState as CustomerLossState
from api.invoices.customer_loss_state import load_customer_loss_state as load_customer_loss_state
from api.invoices.customer_loss_view import build_customer_loss_view as build_customer_loss_view
from api.invoices.customer_loss_write_off import record_invoice_write_off as record_invoice_write_off
