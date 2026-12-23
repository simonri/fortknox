"""A key's categorization that a booking review rule matches is staged, never booked (accounted#130 step 2; port of
src/lib/booking-review/stage-categorization.ts): the v1 categorize door answers 202 with a categorize_transaction pending
operation instead of a refusal, the same operation MCP's gnubok_categorize_transaction stages, so a person approves it in
the app (the approval gate makes that web-only).

Staged from the booking's dry run, so the approver sees the exact lines. A booking the staged operation cannot carry (a
catalog or learned template named by id) is not staged: the door answers the refusal, and the client stages it through
MCP or a person books it in the app.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.agent import service as operations
from api.bookkeeping.rows import pg_value
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.money import to_double
from api.transactions import categorize_core


def _lines(lines: list[Mapping[str, Any]], description: str) -> list[dict[str, Any]]:
  return [{**{k: line[k] for k in ("account_number", "debit_amount", "credit_amount")}, "description": line.get(description) or ""} for line in lines]


async def stage_blocked_categorization(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  transaction_id: str,
  booking: Mapping[str, Any],
  actor: Mapping[str, Any],
  log: Any,
) -> dict[str, Any] | None:
  """stageBlockedCategorization: the staged operation (insert_staged_operation's answer), or None when the booking cannot
  be staged. `booking` is the parsed categorize body, `actor` is {type, id?, label?}."""
  if booking.get("template_id") or booking.get("counterparty_template_id"):
    return None
  dry = await categorize_core.categorize_transaction(
    session,
    user_id,
    company_id,
    transaction_id,
    booking,
    dry_run=True,
    on_booked="refuse",
    invoice_match_intercept=False,
    reverse_charge_box_param="reverse_charge_kind",
    log=log,
  )
  if not dry["ok"] or not dry.get("dryRun"):
    return None
  preview = dry["preview"]
  tx, mapping = preview["transaction"], preview["mappingResult"]
  category = (booking.get("category") or preview["category"]) if booking["is_business"] else "private"
  stated_kind = booking.get("reverse_charge_kind")
  reverse_charge_kind = stated_kind or preview.get("reverse_charge_kind")

  params: dict[str, Any] = {"transaction_id": transaction_id, "category": category, "vat_treatment": booking.get("vat_treatment")}
  if reverse_charge_kind:
    params["reverse_charge_kind"] = reverse_charge_kind
  if stated_kind:
    # The caller named the box (not read off the underlag): the approval holds it against the cost account's own box again.
    params["reverse_charge_box_param"] = "reverse_charge_kind"
  params |= {
    "vat_amount": booking.get("vat_amount"),
    "account_override": booking.get("account_override"),
    "notes": js_trim(booking.get("notes") or "") or None,
  }
  if booking.get("dimensions"):
    params["dimensions"] = booking["dimensions"]
  params["allow_duplicate"] = booking.get("allow_duplicate") is True
  if booking.get("confirm_foreign_seller_vat") is True:
    params["confirm_foreign_seller_vat"] = True
  if booking.get("proposal_id"):
    params["proposal_id"] = booking["proposal_id"][:200]

  preview_data = {
    "debit_account": mapping["debit_account"],
    "credit_account": mapping["credit_account"],
    **({"account_override": booking["account_override"]} if booking.get("account_override") else {}),
    "amount": abs(tx["amount"]),
    "currency": tx["currency"],
    "date": tx["date"],
    "lines": _lines(preview["lines"], "line_description"),
    "vat_lines": _lines(mapping["vat_lines"], "description"),
    "category": preview["category"],
    "underlag": preview.get("underlag"),
    "booking_review": {"staged_because": "booking_review_rule"},
  }
  name = tx.get("merchant_name") or tx.get("description") or "Transaktion"
  return await operations.insert_staged_operation(
    session,
    {
      "company_id": company_id,
      "user_id": user_id,
      "operation_type": "categorize_transaction",
      "title": f"Kategorisera: {name} {js_number(to_double(tx['amount']))} {tx['currency']}",
      "params": pg_value(params),
      "preview_data": pg_value(preview_data),
      "actor": actor,
      "date_for_period_check": pg_value(tx["date"]),
    },
    log,
  )
