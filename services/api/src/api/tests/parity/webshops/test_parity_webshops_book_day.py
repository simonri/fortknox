"""Parity of the webshop day booking with Accounted (recorded by docs/port/tools/parity/record_webshops_book_day.py): the summed
lines, the fingerprint a staged booking pins, the business event and the dagssammanställning of 1,500 seeded days, with refunds,
foreign orders and half öre."""

from typing import Any

from api.bookkeeping.link_stamp import link_basis_columns
from api.webshop_orders.book_day import day_lines_sha256, sum_day_lines, webshop_day_business_event
from api.webshop_orders.day_underlag import build_day_underlag_model


def day_booking(orders: list[dict[str, Any]], per_order: list[list[dict[str, Any]]]) -> dict[str, Any]:
  lines = sum_day_lines(per_order, "Dag")
  model = build_day_underlag_model(
    platform="shopify", store_label="Butiken", date="2026-10-14", payment_method="paypal", orders=orders, lines=lines, voucher_label=None
  )
  return {
    "lines": lines,
    "sha256": day_lines_sha256(lines),
    "rows": [
      {
        "orderNumber": row.order_number,
        "kind": row.kind,
        "paidDate": row.paid_date,
        "country": row.country,
        "currency": row.currency,
        "total": row.total,
        "totalSek": row.total_sek,
        "vatSek": row.vat_sek,
      }
      for row in model.rows
    ],
    "totals": [model.order_count, model.refund_count, model.total_sek, model.vat_sek, model.total_debit, model.total_credit],
    "event": webshop_day_business_event("2026-10-14", model.total_sek, model.vat_sek, link_basis_columns("user_created")),
  }


def test_day_booking_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(day_booking, parity_fixture("webshops/dayBooking.expected.json.gz"))
