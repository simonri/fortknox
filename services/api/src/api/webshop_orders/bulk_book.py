"""POST /webshop-orders/bulk-book (src/app/api/webshop-orders/bulk-book/route.ts): book N selected order/refund rows in one
sweep, each as its OWN verifikat with the standard order template, through the same flow as the single-order route
(book_order.py). One verifikat per day and payment method is the day booking.

The sweep has no reviewing user, so it only books orders whose lines are DERIVED, never guessed (unattended_lines.py).
Partial failure is expected and reported per order: one refused row never aborts the rest. Problems of the request itself
(settings or chart that cannot be read, a revenue template that does not fit) abort the whole sweep before anything books.
"""

from collections.abc import Mapping
from typing import Any

from fastapi.responses import JSONResponse

from api.accounts.ops import DbResult, attempt, db_message
from api.bookkeeping import engine
from api.common.error_messages import get_error_message
from api.common.errors import error_response_from_code
from api.common.js_error import as_js, prop
from api.common.route_context import RouteContext
from api.common.structured_errors import get_error_entry
from api.reports.vat_revenue_accounts import resolve_effective_vat_rate, resolve_revenue_vat_box
from api.vat.eu_countries import is_eu_member_country
from api.vat.moms_box_mapping import MomsBox, get_box_for_account
from api.webshop_orders.book_order import book_order_through_engine, webshop_order_row
from api.webshop_orders.booking_lines import DEFAULT_REVENUE_ACCOUNT_BY_RATE, WEBSHOP_PREFILL_ACCOUNTS, default_entry_date, order_booking_description
from api.webshop_orders.unattended_lines import UnattendedRefusal, ZeroRateTemplate, derive_unattended_order_lines


async def bulk_book_webshop_orders(ctx: RouteContext, body: Mapping[str, Any]) -> JSONResponse:
  """The route's work after its body validated: 200 with results[] as long as at least one order exists for the company."""
  # JSON object keys that are integers iterate in ascending order in JS, which the details lists follow.
  revenue_accounts = dict(sorted((int(rate), account) for rate, account in (body.get("revenue_accounts") or {}).items()))
  # Deduped, in the caller's order for the result list.
  ids = list(dict.fromkeys(body["order_ids"]))
  scope = {"c": str(ctx.company_id)}

  orders = await attempt(
    ctx.session, "SELECT * FROM webshop_orders WHERE id = ANY(CAST(:ids AS uuid[])) AND company_id = CAST(:c AS uuid)", scope | {"ids": ids}
  )
  if orders.error is not None:
    return _read_failed(ctx, "bulk-book order fetch failed", orders)
  order_by_id = {str(row["id"]): webshop_order_row(row) for row in orders.rows}
  if not order_by_id:
    return error_response_from_code("WEBSHOP_ORDER_NOT_FOUND", ctx.log, request_id=ctx.request_id)

  # A failed settings read ABORTS: falling back to the default clearing account would silently book every order against 1686
  # while the user just confirmed a dialog showing their mapped accounts.
  settings = await attempt(ctx.session, "SELECT * FROM webshop_store_settings WHERE company_id = CAST(:c AS uuid)", scope)
  if settings.error is not None:
    return _read_failed(ctx, "bulk-book settings fetch failed; aborting sweep", settings)
  settings_by_store = {(row["platform"], row["store_scope"]): row for row in settings.rows}

  # Template accounts are user-chosen, so they are never auto-created: every one must exist and be active, else one loud
  # refusal naming them beats fifty per-order engine errors. Our own prefill set is exempt: the flow repairs it.
  checked = list(dict.fromkeys(account for account in revenue_accounts.values() if account not in WEBSHOP_PREFILL_ACCOUNTS))
  chart: dict[str, dict[str, Any]] = {}
  if checked:
    chart_rows = await attempt(
      ctx.session,
      """SELECT account_number, account_name, 3 AS account_class, is_active, default_vat_rate, default_vat_treatment FROM chart_of_accounts
          WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:checked)""",
      scope | {"checked": checked},
    )
    if chart_rows.error is not None:
      return _read_failed(ctx, "bulk-book chart lookup failed; aborting sweep", chart_rows)
    chart = {row["account_number"]: row for row in chart_rows.rows if row["is_active"]}
    unknown = [account for account in checked if account not in chart]
    if unknown:
      return error_response_from_code("WEBSHOP_ORDER_REVENUE_ACCOUNT_UNKNOWN", ctx.log, request_id=ctx.request_id, details={"accounts": unknown})

  mismatched = [{"rate": rate, "account": account} for rate, account in revenue_accounts.items() if _rate_mismatch(rate, account, chart)]
  if mismatched:
    return error_response_from_code("WEBSHOP_ORDER_REVENUE_ACCOUNT_RATE_MISMATCH", ctx.log, request_id=ctx.request_id, details={"accounts": mismatched})
  zero_rate = _zero_rate_template(revenue_accounts.get(0), chart)

  # Sequential: each order is its own draft, claim and commit through the engine, and voucher numbers are assigned per commit.
  results = []
  for order_id in ids:
    order = order_by_id.get(order_id)
    if order is None:
      results.append(_refused(order_id, None, _failure_from_code("WEBSHOP_ORDER_NOT_FOUND")))
      continue
    store = settings_by_store.get((order["platform"], order["store_scope"]))
    results.append(await _book_one(ctx, order, store, body.get("payment_account"), revenue_accounts, zero_rate))

  booked = sum(result["success"] for result in results)
  return JSONResponse({"data": {"results": results, "booked_count": booked, "failed_count": len(results) - booked}, "success": True})


async def _book_one(
  ctx: RouteContext,
  order: dict[str, Any],
  settings: Mapping[str, Any] | None,
  payment_account: str | None,
  revenue_accounts: Mapping[int, str],
  zero_rate: ZeroRateTemplate | None,
) -> dict[str, Any]:
  def refused(error: dict[str, Any]) -> dict[str, Any]:
    return _refused(order["id"], order["order_number"], error)

  derived = await derive_unattended_order_lines(
    ctx.session, ctx.company_id, order, settings, ctx.log, payment_account=payment_account, revenue_accounts=revenue_accounts, zero_rate=zero_rate
  )
  if isinstance(derived, UnattendedRefusal):
    return refused(_failure_from_error(derived.error) if derived.code is None else _failure_from_code(derived.code, derived.details))

  entry_date = default_entry_date(derived.order)
  fiscal_period_id = await engine.find_fiscal_period(ctx.session, ctx.company_id, entry_date)
  if not fiscal_period_id:
    return refused(_failure_from_code("NO_OPEN_PERIOD_FOR_DATE"))

  outcome = await book_order_through_engine(
    ctx.session,
    ctx.company_id,
    ctx.user.id,
    derived.order,
    {
      "fiscal_period_id": fiscal_period_id,
      "entry_date": entry_date,
      "description": order_booking_description(derived.order),
      "lines": derived.lines,
    },
    ctx.log,
  )
  if not outcome["ok"]:
    match outcome["kind"]:
      case "claimed_elsewhere":
        return refused(_failure_from_code("WEBSHOP_ORDER_ALREADY_BOOKED"))
      case "not_bookable":
        return refused(_failure_from_code(outcome["failure"]["code"], outcome["failure"].get("details")))
    return refused(_failure_from_error(outcome["error"]))

  entry = outcome["journal_entry"]
  return {
    "order_id": order["id"],
    "order_number": order["order_number"],
    "success": True,
    "journal_entry_id": outcome["journal_entry_id"],
    "voucher_series": entry["voucher_series"],
    "voucher_number": entry["voucher_number"],
    # The orderunderlag PDF archived on the verifikat (#1881); never fatal.
    "underlag_archived": outcome["underlag_archived"],
  }


def _rate_mismatch(rate: int, account: str, chart: Mapping[str, Mapping[str, Any]]) -> bool:
  """Whether a template account does not fit its rate. Output VAT books per rate regardless of the template, and the
  momsdeklaration counts a custom account toward ruta 05 only when the account resolves to that rate, so a mismatched choice
  would drop the sale's base out of ruta 05 while its VAT lands in rutor 10-12. The effective rate is
  resolve_effective_vat_rate, the report's own (#1912). A 0 % slot spans momsfri, export and EU accounts (usually
  unconfigured), so it only refuses a resolved rate that CONTRADICTS 0 %. An account of our own default set is valid only
  for the rate it is the default for."""
  if account in WEBSHOP_PREFILL_ACCOUNTS:
    return DEFAULT_REVENUE_ACCOUNT_BY_RATE[rate] != account
  effective = resolve_effective_vat_rate(chart[account])
  return effective not in (None, 0) if rate == 0 else effective != rate / 100


def _zero_rate_template(account: str | None, chart: Mapping[str, Mapping[str, Any]]) -> ZeroRateTemplate | None:
  """The rate-0 order-context guard (#1912): ruta 36 (varor utanför EU) is wrong for a Swedish or EU country, ruta 40
  (tjänster utom landet) for Sweden, and the EU boxes 35/38/39 for Sweden or a non-EU country. An account without a box gets
  no context check. A DOMESTIC 0 % account (3004, ruta 42) receiving a foreign order stays advisory: the dialog warns.

  Known limitation, as in the TS: WooCommerce stores the BILLING country, while the goods boxes follow the transport, so a
  Swedish-billed order shipped to Norway is refused here; the copy says the check is billing-based and sends the user to the
  single dialog."""
  if not account:
    return None
  box = get_box_for_account(account) if account in WEBSHOP_PREFILL_ACCOUNTS else resolve_revenue_vat_box(chart[account])
  return ZeroRateTemplate(account, box, lambda country: _contradicts_box(box, country))


def _contradicts_box(box: MomsBox | None, country: str) -> bool:
  match box:
    case "36":
      return is_eu_member_country(country)
    case "40":
      return country == "SE"
    case "35" | "38" | "39":
      return country == "SE" or not is_eu_member_country(country)
  return False


def _refused(order_id: str, order_number: str | None, error: dict[str, Any]) -> dict[str, Any]:
  return {"order_id": order_id, "order_number": order_number, "success": False, "error": error}


def _failure_from_code(code: str, details: Mapping[str, Any] | None = None) -> dict[str, Any]:
  """failureFromCode: the envelope for a known structured-error code."""
  entry = get_error_entry(code)
  failure = {"code": code, "message": entry.message_sv if entry else code, "message_en": entry.message_en if entry else code}
  return {**failure, "details": dict(details)} if details else failure


def _failure_from_error(error: Any) -> dict[str, Any]:
  """failureFromError: the envelope for a raised (usually typed bookkeeping) error."""
  code = prop(as_js(error), "code")
  return {
    "code": code if isinstance(code, str) and code else "WEBSHOP_ORDER_BOOKING_FAILED",
    "message": get_error_message(error, context="transaction"),
    "message_en": get_error_message(error, context="transaction", locale="en"),
  }


def _read_failed(ctx: RouteContext, message: str, read: DbResult) -> JSONResponse:
  assert read.error is not None
  ctx.log.error(message, error=db_message(read.error))
  return JSONResponse({"error": get_error_message(read.error, context="transaction")}, status_code=500)
