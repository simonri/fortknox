"""The bank payment queue (payment_orders): each payment counts once, at the order's date, and what it pays drops out of its own source
(port of src/lib/forecast/adapters/payment-orders.ts):

  - supplier_invoice: the invoice counts only for what no order covers (invoices.payable_flows);
  - salary: the run's net pay counts only for what no order covers (salary.py);
  - skattekonto: the payment fills the skattekonto, so it covers the tax charges (tax.py), the way Hem's Betala row counts it
    (skattekonto_payments_covering: a draft nobody approved pays nothing, and a signing nobody finished only for as long as it can
    still finish).

An order still on its way counts on its requested date, or today when that date has passed. An executed order has left the bank: it is
in the opening balance when the bank reported that balance after the execution, and otherwise counts today. Either way it covers what
it paid until the settlement records the payment."""

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import add_days_iso
from api.currency.currency_utils import is_ledger_currency
from api.models.platform import PaymentOrderStatus
from api.money import round_ore
from api.reports.forecast_adapters.repository import ForecastRepository
from api.reports.forecast_types import CashFlow, ForecastCaveat, ForecastWindow
from api.transactions.payments.order_skattekonto_underway import is_skattekonto_payment_underway, skattekonto_payments_covering

_LIVE_STATUSES = (
  PaymentOrderStatus.DRAFT,
  PaymentOrderStatus.APPROVED,
  PaymentOrderStatus.SUBMITTED,
  PaymentOrderStatus.AWAITING_SIGNATURE,
  PaymentOrderStatus.AWAITING_SECOND_SIGNER,
  PaymentOrderStatus.ACCEPTED,
)
"""From draft to accepted at the bank: the payment has not left yet."""

_EXECUTED_LOOKBACK_DAYS = 14
"""How far back an executed payment can still be missing from the opening balance or its settlement."""


class PaymentOrdersResult(NamedTuple):
  flows: list[CashFlow]
  covered_supplier_invoices: dict[str, Decimal]
  """supplier_invoice_id -> what orders pay of it."""
  covered_salary_runs: dict[str, Decimal]
  """salary_run_id -> what orders pay of its net."""
  skattekonto_orders: list[Mapping[str, Any]]
  """The skattekonto payments to count against its charges, for tax.py."""
  caveats: list[ForecastCaveat]


def _cover(covered: dict[str, Decimal], key: str | None, amount: Decimal) -> None:
  if key:
    covered[key] = round_ore(covered.get(key, Decimal(0)) + amount)


def _leaves_bank_on(order: Mapping[str, Any], today: str, balance_times: Mapping[str, datetime]) -> str | None:
  """The day the payment leaves the bank, or None when it is in the opening balance already."""
  if order["status"] != "executed":
    return max(order["requested_execution_date"], today)
  reported = balance_times.get(order["cash_account_id"]) if order["cash_account_id"] else None
  if reported is not None:
    return None if order["executed_at"] and reported >= order["executed_at"] else today
  # No bank balance for the account: the opening is the booked one. A salary payment's bank leg is in the run's voucher; a supplier or
  # skattekonto payment is booked only when its bank row is.
  return None if order["purpose"] == "salary" else today


def payment_order_flows(
  orders: Iterable[Mapping[str, Any]], window: ForecastWindow, balance_times: Mapping[str, datetime], now: datetime | None = None
) -> PaymentOrdersResult:
  """paymentOrderFlows. `balance_times`: cash_account_id -> when the bank reported the balance in the opening."""
  now = now or datetime.now(UTC)
  orders = list(orders)
  flows: list[CashFlow] = []
  supplier_invoices: dict[str, Decimal] = {}
  salary_runs: dict[str, Decimal] = {}
  foreign = 0

  for order in orders:
    executed = order["status"] == "executed"
    if not executed and order["status"] not in _LIVE_STATUSES:
      continue
    # A settled supplier payment is recorded on the invoice: nothing left to cover.
    if executed and order["purpose"] == "supplier_invoice" and order["matched_at"]:
      continue
    if not is_ledger_currency(order["currency"]):
      foreign += 1
      continue
    amount = round_ore(order["amount"])
    if not amount > 0:
      continue
    # A skattekonto draft nobody approved pays nothing, nor does a signing nobody finished once it cannot.
    if order["purpose"] == "skattekonto" and not executed and not is_skattekonto_payment_underway(order, now):
      continue

    if order["purpose"] == "supplier_invoice":
      _cover(supplier_invoices, order["supplier_invoice_id"], amount)
    if order["purpose"] == "salary":
      _cover(salary_runs, order["salary_run_id"], amount)

    date = _leaves_bank_on(order, window["today"], balance_times)
    if date is None or date > window["end"]:
      continue
    flows.append(
      CashFlow(
        date=date,
        direction="out",
        amount=amount,
        kind="known",
        source="payment_order",
        estimate=False,
        counterparty=order["payee_name"],
        reference=order["reference"],
        ref={"type": "payment_order", "id": order["id"]},
        confidence=None,
      )
    )

  caveats: list[ForecastCaveat] = []
  if foreign > 0:
    caveats.append(
      {
        "code": "FOREIGN_CURRENCY_PAYMENTS_LEFT_OUT",
        "message_sv": f"{foreign} betalning i annan valuta än SEK ingår inte i prognosen.",
        "message_en": f"{foreign} payment(s) in a currency other than SEK are not in the forecast.",
      }
    )
  return PaymentOrdersResult(flows, supplier_invoices, salary_runs, [o for o in orders if o["purpose"] == "skattekonto"], caveats)


def skattekonto_payments_in_flight(orders: Iterable[Mapping[str, Any]], snapshot_fetched_at: datetime | None, now: datetime | None = None) -> Decimal:
  """skattekontoPaymentsInFlight: what the skattekonto payments add to the saldo the charges are drawn from (see
  skattekonto_payments_covering)."""
  return skattekonto_payments_covering((o for o in orders if is_ledger_currency(o["currency"])), snapshot_fetched_at, now or datetime.now(UTC))


async def load_payment_orders(session: AsyncSession, company_id: UUID | str, today: str) -> list[dict[str, Any]]:
  """loadPaymentOrders: the orders on their way and those executed lately: an older executed payment is in every balance and settled."""
  repository = ForecastRepository(session, company_id)
  since = datetime.fromisoformat(f"{add_days_iso(today, -_EXECUTED_LOOKBACK_DAYS)}T00:00:00+00:00")
  return [*await repository.live_payment_orders(_LIVE_STATUSES), *await repository.executed_payment_orders(since)]
