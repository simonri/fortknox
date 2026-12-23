"""Booking-template library helpers (port of lib/bookkeeping/template-library.ts, at f55bc8614).

applyTemplate (a template's line pattern at a total, as JournalEntryForm FormLines), getTemplateScope,
linesWithoutDimensions, the skattekonto line mapping of the system packs, convertLibraryToBookingTemplate (a simple library
template in the static BookingTemplate shape the transaction picker uses), templateShareLines / reverseChargeBasisPairLegs,
templateAccountNames and deriveTemplateLinesFromBooking (the "Spara som mall" inverse of applyTemplate). The web twin is
apps/web/src/lib/bookkeeping/template-library.ts.

Amounts are the TS's doubles; FormLine amounts are the strings formatAmountInput prints.
"""

import math
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.gross_split import gross_vat, net_vat, treatment_for_rate
from api.bookkeeping.vat_entries import RC_BASIS_OFFSET_ACCOUNT, is_reverse_charge_basis_leg, is_reverse_charge_vat_account
from api.common.js_number import js_parse_float
from api.common.zod import js_trim
from api.dimensions import service as dimensions
from api.money import format_amount_input, from_double, js_math_round, round_ore_double, to_double
from api.reports.vat_filing_gate import rc_basis_account_rate

LIBRARY_TEMPLATE_PREFIX = "library:"
"""Prefix for library template ids when they are mapped into the static BookingTemplate shape the picker uses."""

type TemplateScope = Literal["system", "team", "company"]


def is_library_template_id(template_id: str) -> bool:
  return template_id.startswith(LIBRARY_TEMPLATE_PREFIX)


def apply_template(lines: Sequence[Mapping[str, Any]], total_amount: Any) -> list[dict[str, Any]]:
  """applyTemplate: a template's line pattern at `total_amount`, as JournalEntryForm FormLines.

  1. VAT lines on ordinary accounts: total x rate / (1 + rate) (the VAT inside a VAT-inclusive total).
  2. VAT lines on fiktiv-moms accounts (reverse charge/import, 2614 etc.): total x rate, on top of the total, which is
     the beskattningsunderlag; extracting rate/(1+rate) would understate rutor 30-32 and 48.
  3. Settlement and business lines: total x ratio (default 1).
  4. A business line's dimensions bag, when it has one, is copied onto the form line; no other line gets one.
  """
  total = to_double(total_amount)
  result: list[dict[str, Any]] = []
  for line in lines:
    vat_rate = line.get("vat_rate")
    if line.get("type") == "vat" and vat_rate:
      rate = to_double(vat_rate)
      amount = net_vat(total, rate) if is_reverse_charge_vat_account(line["account"]) else gross_vat(total, rate)
    else:
      ratio = line.get("ratio")
      amount = round_ore_double(total * (1.0 if ratio is None else to_double(ratio)))
    form_line: dict[str, Any] = {
      "account_number": line["account"],
      "debit_amount": format_amount_input(amount, ".") if line.get("side") == "debit" else "",
      "credit_amount": format_amount_input(amount, ".") if line.get("side") == "credit" else "",
      "line_description": line.get("label"),
    }
    bag = dimensions.merge_dimension_bags(None, line.get("dimensions")) if line.get("type") == "business" else None
    if bag:
      form_line["dimensions"] = bag
    result.append(form_line)
  return result


def get_template_scope(template: Mapping[str, Any]) -> TemplateScope:
  """Where a template comes from: the system set, a team, or the company."""
  if template.get("is_system"):
    return "system"
  if template.get("team_id"):
    return "team"
  return "company"


def library_lines_touch_skattekonto(lines: Sequence[Mapping[str, Any]] | None) -> bool:
  """libraryLinesTouchSkattekonto: whether a library template's lines name the skattekonto (1630)."""
  from api.skatteverket.service import template_touches_skattekonto

  return template_touches_skattekonto([line.get("account") for line in lines or []])


def library_lines_for_skattekonto(lines: list[dict[str, Any]], skattekonto_account: str | None) -> list[dict[str, Any]]:
  """libraryLinesForSkattekonto: a system library template's lines with 1630 booked on the company's skattekonto
  account (2012 for an enskild firma that runs it there, PH 175); the lines as they are otherwise."""
  from api.skatteverket.service import template_skattekonto_account

  if not skattekonto_account or not library_lines_touch_skattekonto(lines):
    return lines
  return [{**line, "account": template_skattekonto_account(line["account"], skattekonto_account)} for line in lines]


async def library_lines_for_company_skattekonto(session: AsyncSession, company_id: Any, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
  """libraryLinesForCompanySkattekonto: library_lines_for_skattekonto with this company's skattekonto account, read
  (resolve_skattekonto_account, which raises when it cannot be read) only when the lines name the skattekonto."""
  from api.skatteverket.service import resolve_skattekonto_account

  if not library_lines_touch_skattekonto(lines):
    return lines
  return library_lines_for_skattekonto(lines, await resolve_skattekonto_account(session, company_id))


def lines_without_dimensions(lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """linesWithoutDimensions: the lines without their dimensions bag (a team template, or an imported one, never
  carries another company's codes)."""
  return [{key: value for key, value in line.items() if key != "dimensions"} for line in lines]


def convert_library_to_booking_template(lib: Mapping[str, Any]) -> dict[str, Any] | None:
  """convertLibraryToBookingTemplate: a user-created library template in the static BookingTemplate shape.

  Only simple shapes (one business line and one settlement line on opposite sides, optionally VAT lines) convert;
  anything richer must go through the full journal entry form (None). The id is prefixed with "library:" so
  downstream code looks it up through the library APIs rather than the static registry.
  """
  lines = lib.get("lines")
  if not isinstance(lines, list):
    return None
  business = [line for line in lines if line.get("type") == "business"]
  settlement = [line for line in lines if line.get("type") == "settlement"]
  vat = [line for line in lines if line.get("type") == "vat"]
  if len(business) != 1 or len(settlement) != 1:
    return None
  if business[0].get("side") == settlement[0].get("side"):
    return None

  debit_line = business[0] if business[0].get("side") == "debit" else settlement[0]
  credit_line = business[0] if business[0].get("side") == "credit" else settlement[0]
  direction = "expense" if business[0].get("side") == "debit" else "income"

  vat_treatment: str | None = None
  vat_rate = 0.0
  if vat:
    input_vat = next((v for v in vat if v.get("side") == "debit" and v.get("vat_rate")), None) or next((v for v in vat if v.get("vat_rate")), None)
    if input_vat is not None and input_vat.get("vat_rate"):
      treatment = treatment_for_rate(to_double(input_vat["vat_rate"]))
      if treatment:
        vat_treatment = treatment
        vat_rate = to_double(input_vat["vat_rate"])
    # Reverse charge is recognised by the presence of 2614/2624/2634 (fictitious output VAT).
    if any(v.get("account") in ("2614", "2624", "2634") for v in vat):
      vat_treatment = "reverse_charge"

  description = lib.get("description")
  template: dict[str, Any] = {
    "id": f"{LIBRARY_TEMPLATE_PREFIX}{lib['id']}",
    "name_sv": lib.get("name"),
    "name_en": lib.get("name"),
    "group": "financial",
    "direction": direction,
    "entity_applicability": lib.get("entity_type") if lib.get("entity_type") is not None else "all",
    "debit_account": debit_line.get("account"),
    "credit_account": credit_line.get("account"),
    "vat_treatment": vat_treatment,
    "vat_rate": from_double(vat_rate),
    "deductibility": "full",
  }
  if description:
    template["special_rules_sv"] = description
  template.update(
    {
      "mcc_codes": [],
      "keywords": [],
      "risk_level": "NONE",
      "requires_review": False,
      "impact_score": 0,
      "auto_match_confidence": Decimal(0),
      "default_private": False,
      "fallback_category": "expense_other" if direction == "expense" else "income_services",
      "description_sv": description or "",
      "common": False,
    }
  )
  return template


def reverse_charge_basis_pair_legs(accounts: Sequence[str]) -> Callable[[str], bool]:
  """reverseChargeBasisPairLegs: tells the legs of a reverse-charge basis pair booked beside the user's own cost line
  (45xx D / 4598 K, crm#1096). The pair nets to zero and is no part of the payment: never the total, the settlement leg
  or one of the shares. Only beside the 4598 offset: without it a 45xx line is the cost line itself."""
  has_offset = RC_BASIS_OFFSET_ACCOUNT in accounts
  return lambda account: has_offset and is_reverse_charge_basis_leg(account)


def template_share_lines(lines: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
  """templateShareLines: the cost/revenue lines whose ratios split a template's total: the business lines without a basis
  pair's legs."""
  is_basis_pair_leg = reverse_charge_basis_pair_legs([line["account"] for line in lines])
  return [line for line in lines if line.get("type") == "business" and not is_basis_pair_leg(line["account"])]


# Standard Swedish VAT rates a template line can carry (the template editor's rate selector); 0 = no/foreign VAT.
_STANDARD_VAT_RATES = (0.25, 0.12, 0.06, 0.0)
_FOUR_DIGITS = re.compile(r"^[0-9]{4}$")


def _snap_vat_rate(vat_amount: float, total: float, is_reverse_charge: bool) -> float:
  """The nearest standard rate to a VAT line's implied rate: vat / (total - vat) for an ordinary line, vat / total for
  a fiktiv-moms line (the total is the base)."""
  base = total if is_reverse_charge else total - vat_amount
  implied = vat_amount / base if base > 0 else 0.0
  best = 0.25
  for rate in _STANDARD_VAT_RATES:
    if abs(rate - implied) < abs(best - implied):
      best = rate
  return best


def _fiktiv_rate_from_basis(vat_amount: float, rows: Sequence[Mapping[str, Any]]) -> float | None:
  """fiktivRateFromBasis: the rate of a fiktiv-moms leg read from the basis it was self-assessed on: a reverse-charge basis
  line whose amount at the account's own rate is the leg's amount, to the öre. A split verifikat books the fiktiv moms on
  one cost line's share, which the whole total misreads. None without such a line."""
  for row in rows:
    rate = rc_basis_account_rate(row["account"])
    if rate is not None and abs(js_math_round(net_vat(row["amount"], rate) * 100) - js_math_round(vat_amount * 100)) <= 1:
      return rate
  return None


def template_account_names(chart: Sequence[Mapping[str, Any]], catalog: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """templateAccountNames: account number to name for the labels of a template derived from a booking: the company's own
  chart first, the BAS catalogue for a standard account it has not activated yet (crm#1821)."""
  names = {account["account_number"]: account["account_name"] for account in catalog}
  for account in chart:
    if js_trim(account.get("account_name") or ""):
      names[account["account_number"]] = account["account_name"]
  return names


def _parse_amount(raw: Any) -> float:
  """`Math.abs(parseFloat(raw) || 0)`."""
  parsed = js_parse_float(raw if isinstance(raw, str) else str(raw))
  return abs(parsed) if parsed and not math.isnan(parsed) else 0.0


def derive_template_lines_from_booking(rows: Sequence[Mapping[str, Any]], account_names: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
  """deriveTemplateLinesFromBooking: amount-parameterised template lines from a concrete, balanced booking, the
  inverse of apply_template ("Spara som mall").

  The total is the larger of the debit and credit sums, leaving out fiktiv-moms legs and a 45xx/4598 basis pair (they net
  to zero and are no part of the payment). A 26xx line becomes a VAT line with its rate snapped to a standard rate, a
  fiktiv-moms leg at the rate of the basis line it was self-assessed on when the booking has one. The non-VAT line closest
  to the total becomes the settlement leg (ratio 1; equal distances prefer a bank or cash line, BAS 19xx, then a credit
  leg, then the later row); every other line a business line with ratio amount / total (4 decimals) and the row's
  dimensions bag. Rows without a 4-digit account or an amount are dropped; [] when fewer than two lines remain or the
  total is not positive.
  """
  names = account_names or {}
  parsed: list[dict[str, Any]] = []
  for row in rows:
    account = js_trim(row["account_number"])
    debit = _parse_amount(row["debit_amount"])
    credit = _parse_amount(row["credit_amount"])
    side = "debit" if debit >= credit else "credit"
    amount = max(debit, credit)
    if _FOUR_DIGITS.search(account) and amount > 0:
      parsed.append({"account": account, "side": side, "amount": amount, "dimensions": dimensions.merge_dimension_bags(None, row.get("dimensions"))})
  if len(parsed) < 2:
    return []

  is_basis_pair_leg = reverse_charge_basis_pair_legs([row["account"] for row in parsed])
  sum_debit = 0.0
  sum_credit = 0.0
  for row in parsed:
    if is_reverse_charge_vat_account(row["account"]) or is_basis_pair_leg(row["account"]):
      continue
    if row["side"] == "debit":
      sum_debit += row["amount"]
    else:
      sum_credit += row["amount"]
  total = round_ore_double(max(sum_debit, sum_credit))
  if total <= 0:
    return []

  def is_vat(account: str) -> bool:
    return account.startswith("26")

  settlement_index = -1
  best_distance = math.inf
  best_is_credit = False
  best_is_cash = False
  for index, row in enumerate(parsed):
    if is_vat(row["account"]) or is_basis_pair_leg(row["account"]):
      continue
    distance = abs(row["amount"] - total)
    is_cash = is_cash_ledger(row["account"])
    is_credit = row["side"] == "credit"
    closer = distance < best_distance - 0.005
    tie = abs(distance - best_distance) <= 0.005
    tie_wins = tie and (is_cash if is_cash != best_is_cash else (is_credit or not best_is_credit))
    if settlement_index == -1 or closer or tie_wins:
      settlement_index = index
      best_distance = distance
      best_is_credit = is_credit
      best_is_cash = is_cash

  def label(account: str) -> str:
    name = names.get(account)
    return (js_trim(name) if isinstance(name, str) else "") or account

  derived: list[dict[str, Any]] = []
  for index, row in enumerate(parsed):
    account = row["account"]
    if is_vat(account):
      is_fiktiv = is_reverse_charge_vat_account(account)
      rate = _fiktiv_rate_from_basis(row["amount"], parsed) if is_fiktiv else None
      if rate is None:
        rate = _snap_vat_rate(row["amount"], total, is_fiktiv)
      derived.append({"account": account, "label": label(account), "side": row["side"], "type": "vat", "vat_rate": from_double(rate)})
    elif index == settlement_index:
      derived.append({"account": account, "label": label(account), "side": row["side"], "type": "settlement", "ratio": 1})
    else:
      ratio = js_math_round((row["amount"] / total) * 10000) / 10000
      business: dict[str, Any] = {"account": account, "label": label(account), "side": row["side"], "type": "business", "ratio": from_double(ratio)}
      if row["dimensions"]:
        business["dimensions"] = row["dimensions"]
      derived.append(business)
  return derived
