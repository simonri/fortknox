/**
 * Oracle for webshops.api.01's early ports: the lines a webshop order books with, its gap, routing and hints
 * (lib/webshop-orders/booking-lines.ts, country-routing.ts), and what is wrong with a store's country rules
 * (country-rule-checks.ts). Recorded by docs/port/tools/parity/record_webshops_booking.py.
 */

import * as booking from "@/lib/webshop-orders/booking-lines";
import * as checks from "@/lib/webshop-orders/country-rule-checks";

export function booked(
  order: any,
  settings: any,
  paymentAccount: string | null,
  revenueAccounts: any,
) {
  const routing = booking.routeOrder(order, settings);
  const { lines, gap } = booking.buildOrderBooking({
    order,
    settings,
    paymentAccount: paymentAccount ?? undefined,
    revenueAccounts,
  });
  return {
    lines,
    gap,
    country: routing.country,
    unrouted: routing.unroutedRates,
    unknown: routing.destinationUnknown,
    unsupported: booking.unsupportedSwedishRates(routing),
    warnings: booking.resolveBookingWarnings(order, settings),
    description: booking.orderBookingDescription(order),
  };
}

export function ruleProblems(rules: any[], rows: any[]) {
  const chart = new Map(rows.map((row) => [row.account_number, row]));
  return {
    problems: checks.countryRuleProblems(rules, chart),
    oss: checks.ossRevenueAccounts(rules),
  };
}
