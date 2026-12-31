/**
 * Oracle for webshops.api.07: the summed lines of a webshop day booking, their fingerprint and business event
 * (lib/webshop-orders/book-day.ts), and the dagssammanställning's model (lib/webshop-orders/day-underlag.tsx).
 * Recorded by docs/port/tools/parity/record_webshops_book_day.py.
 */

import * as bookDay from "@/lib/webshop-orders/book-day";
import * as underlag from "@/lib/webshop-orders/day-underlag";

export function dayBooking(orders: any[], perOrder: any[]) {
  const lines = bookDay.sumDayLines(perOrder, "Dag");
  const model = underlag.buildDayUnderlagModel({
    platform: "shopify",
    storeLabel: "Butiken",
    date: "2026-10-14",
    paymentMethod: "paypal",
    orders,
    lines,
    voucherLabel: null,
  });
  return {
    lines,
    sha256: bookDay.dayLinesSha256(lines),
    rows: model.rows,
    totals: [
      model.orderCount,
      model.refundCount,
      model.totalSek,
      model.vatSek,
      model.totalDebit,
      model.totalCredit,
    ],
    event: bookDay.webshopDayBusinessEvent(
      "2026-10-14",
      model.totalSek,
      model.vatSek,
      {
        link_basis: "user_created",
        link_evidence: null,
      } as any,
    ),
  };
}
