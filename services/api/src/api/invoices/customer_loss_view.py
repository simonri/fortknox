"""What the invoice page and the kundförlust dialog show (port of src/lib/customer-loss/view.ts; build spec 3.10): whether the menu entry
shows, what each kind would book right now, the reserve held, and the decisions already made. Read-only."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.invoices.customer_loss_amounts import live_rows, recovery_closing_amounts, recovery_left
from api.invoices.customer_loss_confirmed import plan_confirmed
from api.invoices.customer_loss_doubtful import DoubtfulPlan, plan_doubtful
from api.invoices.customer_loss_eligibility import customer_loss_menu_visible, open_claim_refusal
from api.invoices.customer_loss_state import CustomerLossState

_DECISION = ("id", "kind", "entry_date", "amount", "net_amount", "vat_amount", "journal_entry_id", "evidence_document_id", "reason")


def build_customer_loss_view(state: CustomerLossState, *, enabled: bool, today: str) -> dict[str, Any]:
  """buildCustomerLossView: Accounted's CustomerLossView, spelled as the page reads it. `enabled` is CUSTOMER_LOSS_ENABLED: the menu and
  every new decision."""
  case_open = state.latest_case is not None and state.latest_case["is_open"] is True
  live = {r["id"] for r in live_rows(state.rows)}
  return {
    "enabled": enabled,
    "menuVisible": enabled and customer_loss_menu_visible(state.invoice, state.latest_case, today),
    "invoiceStatus": state.invoice["status"],
    "accountingMethod": state.accounting_method,
    "booked": state.booked,
    "remaining": state.invoice["remaining_amount"],
    "reserve": state.reserve,
    "caseOpen": case_open,
    "doubtful": _doubtful(state),
    "confirmed": _confirmed(state),
    "recovery": _recovery(state, enabled=enabled, case_open=case_open),
    "decisions": [{**{key: r[key] for key in _DECISION}, "annulled": r["kind"] != "annulled" and r["id"] not in live} for r in state.rows],
  }


def _preview(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  return [{key: line[key] for key in ("account_number", "debit_amount", "credit_amount")} for line in lines]


def _doubtful(state: CustomerLossState) -> dict[str, Any]:
  plan = plan_doubtful(state)
  if not isinstance(plan, DoubtfulPlan):
    return {"available": False, "refusal": plan["code"]}
  return {"available": True, "reserve": plan.reserve, "vat": plan.vat, "lines": _preview(plan.lines)}


def _confirmed(state: CustomerLossState) -> dict[str, Any]:
  """`lines` None: never booked (kontantmetoden), no voucher."""
  refusal = open_claim_refusal(state)
  if refusal:
    return {"available": False, "refusal": refusal}
  plan = plan_confirmed(state)
  return {
    "available": True,
    "amount": plan.amount,
    "net": plan.net,
    "vat": plan.vat,
    "shares": plan.shares,
    "reserveReleased": plan.reserve_released,
    "lines": _preview(plan.lines) if plan.lines is not None else None,
  }


def _recovery(state: CustomerLossState, *, enabled: bool, case_open: bool) -> dict[str, Any] | None:
  """On a written-off invoice: how much a recovery can still take, and the other amounts that close the claim (what the invoice asked
  for, a öresavrundning away). caseOpen: the collection case is still open, so a payment straight to the company is not booked here until
  the case is closed or withdrawn."""
  if state.invoice["status"] != "written_off" or state.confirmed is None:
    return None
  left = max(Decimal(0), recovery_left(state.confirmed, [r for r in live_rows(state.rows) if r["kind"] == "recovered"]))
  booked = bool(state.confirmed["journal_entry_id"])
  return {
    "booked": booked,
    "left": left,
    "closing": recovery_closing_amounts(left=left, total=state.invoice["total"], basis=state.basis, to_pay_rounding=state.to_pay_rounding),
    "caseOpen": case_open,
    "available": enabled and booked and not case_open,
  }
