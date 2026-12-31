"""From a POS day (the contract's model) and the connection's settings to the day's status and its daily takings voucher (port of
src/lib/pos-sales/evaluate.ts). Provider-neutral and pure, so the booking, the list, the preview and the tests all agree.

The voucher (gemensam verifikation, BFL 5 kap 6 §; BFNAR 2013:2 p. 6.10 wants the split between cash and card visible in it):

  debit   each way of paying, on its account, one line per kind and method
  credit  sales per VAT rate, net, on the rate's revenue account
  credit  output VAT per rate
  credit  tips, on the tips account (paid on top of sales)
  either  a rounding difference up to max_rounding, on the rounding account

Negative amounts (a day with more refunds than sales on some line) swap sides, so every line has exactly one positive side.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from functools import reduce
from operator import add
from typing import Any, Literal, NotRequired, TypedDict

from api.common.js_json import js_number
from api.common.shared_types import CreateJournalEntryLineInput
from api.money import Number, js_math_round, to_double
from api.webshop_orders.pos_settings import PosSalesSettings
from api.webshop_orders.pos_types import PosDay

type PosReviewCode = Literal["tender_unmapped", "vat_rate_unmapped", "not_balanced", "payments_without_sales", "provider_issue"]


class PosReviewReason(TypedDict):
  """Stored in pos_sales_days.review_reasons, so its numbers are JSON numbers."""

  code: PosReviewCode
  params: dict[str, str | int | float]
  """Values the UI interpolates; never prose."""
  message: NotRequired[str]
  """For provider_issue: the service's own wording (Swedish), shown as is."""


@dataclass(frozen=True, slots=True)
class PosDayEvaluation:
  status: Literal["ready", "needs_review", "empty"]
  reasons: list[PosReviewReason] = field(default_factory=list)
  acknowledgeable: bool = False
  """True when every reason is a provider issue: a person may book after reading the report."""


@dataclass(frozen=True, slots=True)
class PosDayEntry:
  lines: list[CreateJournalEntryLineInput] = field(default_factory=list)
  rounding_amount: Decimal = Decimal(0)
  """Signed, kronor: positive = credited to the rounding account."""
  problems: list[PosReviewReason] = field(default_factory=list)
  """Reasons the voucher cannot be built; empty when `lines` balance."""


_TENDER_LABELS = {
  "card": "Kortbetalningar",
  "swish": "Swish",
  "cash": "Kontant",
  "gift_card": "Inlösta presentkort",
  "invoice": "Fakturabetalningar",
  "prepaid": "Förbetalt",
  "other": "Betalsätt",
}


def _ore(amount: Number) -> int:
  return int(js_math_round(to_double(amount) * 100))


def _kronor(amount_ore: int) -> Decimal:
  return Decimal(amount_ore) / 100


def json_number(amount: Number) -> int | float:
  value = to_double(amount)
  return int(value) if value.is_integer() else value


def _line(account_number: str, side: Literal["debit", "credit"], amount_ore: int, description: str) -> list[CreateJournalEntryLineInput]:
  """A signed amount as one journal line on the side its sign says; none for zero."""
  if amount_ore == 0:
    return []
  debit = (side == "debit") == (amount_ore > 0)
  amount = _kronor(abs(amount_ore))
  return [
    {
      "account_number": account_number,
      "debit_amount": amount if debit else Decimal(0),
      "credit_amount": Decimal(0) if debit else amount,
      "line_description": description,
    }
  ]


def _is_empty_day(day: PosDay) -> bool:
  return _ore(day["sales"]["gross"]) == 0 and _ore(day["tips"]) == 0 and all(_ore(t["amount"]) == 0 for t in day["tenders"])


def _total_ore(lines: Sequence[CreateJournalEntryLineInput], side: Literal["debit_amount", "credit_amount"]) -> int:
  return sum(_ore(line[side]) for line in lines)


def build_pos_day_entry(day: PosDay, settings: PosSalesSettings) -> PosDayEntry:
  lines: list[CreateJournalEntryLineInput] = []
  problems: list[PosReviewReason] = []

  for tender in day["tenders"]:
    amount = _ore(tender["amount"])
    if amount == 0:
      continue
    kind, method = tender["kind"], tender["method"]
    account = settings["tender_accounts"].get(kind)
    if not account:
      problems.append({"code": "tender_unmapped", "params": {"kind": kind, "method": method, "amount": json_number(tender["amount"])}})
      continue
    lines += _line(account, "debit", amount, f"{_TENDER_LABELS['other']} {method}" if kind == "other" else _TENDER_LABELS[kind])

  for group in day["vatGroups"]:
    rate = js_number(to_double(group["ratePercent"]))
    revenue_account = settings["revenue_accounts"].get(rate)
    vat_account = None if rate == "0" else settings["vat_accounts"].get(rate)
    net, vat = _ore(group["net"]), _ore(group["vat"])
    if not revenue_account or (vat != 0 and not vat_account):
      if net != 0 or vat != 0:
        problems.append({"code": "vat_rate_unmapped", "params": {"rate": json_number(group["ratePercent"]), "gross": json_number(group["gross"])}})
      continue
    lines += _line(revenue_account, "credit", net, "Försäljning utan moms" if rate == "0" else f"Försäljning {rate} % moms")
    if vat_account:
      lines += _line(vat_account, "credit", vat, f"Utgående moms {rate} %")

  lines += _line(settings["tips_account"], "credit", _ore(day["tips"]), "Dricks att betala ut till personalen")

  if problems:
    return PosDayEntry(problems=problems)

  debit = _total_ore(lines, "debit_amount")
  difference = debit - _total_ore(lines, "credit_amount")
  if difference != 0:
    if abs(difference) > _ore(settings["max_rounding"]):
      return PosDayEntry(problems=[{"code": "not_balanced", "params": {"difference": json_number(_kronor(difference))}}])
    lines += _line(settings["rounding_account"], "credit", difference, "Öres- och kronutjämning")
  if all(line["debit_amount"] == 0 for line in lines) or all(line["credit_amount"] == 0 for line in lines):
    return PosDayEntry(problems=[{"code": "payments_without_sales", "params": {"amount": json_number(_kronor(debit))}}])
  return PosDayEntry(lines=lines, rounding_amount=_kronor(difference))


def evaluate_pos_day(day: PosDay, settings: PosSalesSettings) -> PosDayEvaluation:
  if _is_empty_day(day):
    return PosDayEvaluation(status="empty")

  reasons: list[PosReviewReason] = []
  if _ore(day["sales"]["gross"]) == 0:
    # Doubles added left to right, as the TS: the amount decides whether build_pos_day_entry's own reason is the same one.
    paid = reduce(add, (to_double(t["amount"]) for t in day["tenders"]), 0.0)
    reasons.append({"code": "payments_without_sales", "params": {"amount": json_number(paid)}})
  for problem in build_pos_day_entry(day, settings).problems:
    if problem not in reasons:
      reasons.append(problem)
  blocking = len(reasons)
  reasons += [{"code": "provider_issue", "params": {"code": issue["code"]}, "message": issue["message"]} for issue in day["issues"]]
  if not reasons:
    return PosDayEvaluation(status="ready")
  return PosDayEvaluation(status="needs_review", reasons=reasons, acknowledgeable=blocking == 0)


def pos_day_description(day: PosDay | dict[str, Any], venue_name: str, provider_name: str) -> str:
  """The voucher text: what, when, where, and from which system."""
  return f"Dagskassa {day['businessDate']} {venue_name} ({provider_name})"
