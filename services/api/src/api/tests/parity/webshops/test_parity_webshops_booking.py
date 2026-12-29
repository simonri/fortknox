"""Parity of the webshop booking lines and country rules with Accounted (recorded by
docs/port/tools/parity/record_webshops_booking.py): every line, gap, routing and hint of 4,000 orders, and the problems of
3,000 rule sets."""

from dataclasses import asdict
from typing import Any

from api.webshop_orders import booking_lines, country_rule_checks


def booked(order: dict[str, Any], settings: dict[str, Any] | None, payment_account: str | None, template: dict[str, str] | None) -> dict[str, Any]:
  routing = booking_lines.route_order(order, settings)
  revenue_accounts = {int(rate): account for rate, account in template.items()} if template else None
  booking = booking_lines.build_order_booking(order=order, settings=settings, payment_account=payment_account, revenue_accounts=revenue_accounts)
  return {
    "lines": booking.lines,
    "gap": asdict(booking.gap) if booking.gap else None,
    "country": routing.country,
    "unrouted": routing.unrouted_rates,
    "unknown": routing.destination_unknown,
    "unsupported": booking_lines.unsupported_swedish_rates(routing),
    "warnings": booking_lines.resolve_booking_warnings(order, settings),
    "description": booking_lines.order_booking_description(order),
  }


def rule_problems(rules: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
  chart = {row["account_number"]: row for row in rows}
  return {"problems": country_rule_checks.country_rule_problems(rules, chart), "oss": country_rule_checks.oss_revenue_accounts(rules)}


def test_booking_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(booked, parity_fixture("webshops/booked.expected.json.gz"))


def test_country_rule_problems_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(rule_problems, parity_fixture("webshops/ruleProblems.expected.json.gz"))
