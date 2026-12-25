"""The Skattekonto page's browser read of the company's bank payments (src/app/(dashboard)/skattekonto/page.tsx)."""

from uuid import UUID

from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.accounts.ops import DbResult, attempt
from api.bookkeeping.rows import pg_row
from api.common.error_messages import get_error_message
from api.common.route_context import RouteContext, with_route_context
from api.tax.router import router
from api.transactions.payments.order_skattekonto_underway import SKATTEKONTO_PAYMENT_COVER_STATUSES

_COVER_SQL = """
  SELECT o.amount, o.status, o.executed_at,
         CASE WHEN b.id IS NOT NULL THEN json_build_object('status', b.status, 'signing_started_at', b.signing_started_at) END AS signing
    FROM payment_orders o
    LEFT JOIN payment_order_batches b ON b.id = o.batch_id AND b.company_id = o.company_id
   WHERE o.company_id = CAST(CAST(:company_id AS text) AS uuid) AND o.purpose = 'skattekonto'
     AND o.status = ANY(CAST(:statuses AS text[]))
   ORDER BY o.created_at, o.id"""


async def _read_skattekonto_payment_cover(session: AsyncSession, company_id: UUID) -> DbResult:
  return await attempt(session, _COVER_SQL, {"company_id": str(company_id), "statuses": list(SKATTEKONTO_PAYMENT_COVER_STATUSES)})


@router.get("/skattekonto/payment-orders", summary="The bank payments to the skattekonto the saldo may not show yet", response_model=None)
@with_route_context("skattekonto.payment_orders")
async def read_skattekonto_payment_orders(ctx: RouteContext) -> Response:
  """Fortknox-only: the page's supabase-js read. `{data: [{amount, status, executed_at, signing: {status,
  signing_started_at} | null}]}`, the orders skattekontoPaymentsCovering (apps/web/src/lib/payments/orders/
  skattekonto-underway.ts) sums."""
  orders = await _read_skattekonto_payment_cover(ctx.session, ctx.company_id)
  if orders.error:
    return JSONResponse({"error": get_error_message(orders.error)}, status_code=500)
  return JSONResponse({"data": [pg_row(row) for row in orders.rows]})
