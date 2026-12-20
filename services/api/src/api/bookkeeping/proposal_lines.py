"""Proposed-kontering line computation (port of lib/bookkeeping/proposal-lines.ts), shared by the proposal preview and
the "Andra rader" hand-off into the manual booking dialog.

ENGINE PARITY IS THE CONTRACT: every branch reproduces, to the öre, what the matching engine path books:
  - category branch      -> build_mapping_result_from_category (category_mapping)
  - static template      -> build_mapping_result_from_template (booking_templates)
  - legacy counterparty  -> build_mapping_result_from_counterparty_template's legacy single-pair path
  - line pattern         -> build_multi_line_mapping_result (counterparty_templates)
  - line assembly/nets   -> build_transaction_entry_lines (transaction_entries)

So VAT is single-rounded and the net leg is always gross minus the rounded VAT; the counterparty branches use the
engine's plain `Math.round(x*100)/100` (`_engine_round`) while the category and static-template branches split the gross
with gross_vat, exactly as the engine paths do; sign-mismatched counterparty matches are mirrored as the server mirrors them; the 3740 rounding
leg follows the engine's sign rule (#1898). Nothing here writes to the ledger.

The money runs in the TS's doubles, as in propose_send_lines; a line's amount leaves as Decimal (the double's shortest
digits). The input keeps the TS's camelCase keys
(ProposalLinesInput); a proposal line is {side: 'debet'|'kredit', account, amount, settlement?} with `settlement`
present only on the money leg. Form lines are JournalEntryForm's FormLine (amount strings).
"""

import math
import re
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.category_mapping import books_reverse_charge_purchase, get_category_account_mapping, is_category_reversal
from api.bookkeeping.counterparty_templates import legacy_template_direction, pattern_direction
from api.bookkeeping.gross_split import gross_vat
from api.bookkeeping.vat_entries import (
  DEFAULT_REVERSE_CHARGE_KIND,
  BankRowNature,
  bank_row_vat_lines,
  cost_account_reports_rc_basis,
  generate_reverse_charge_purchase_lines,
  get_vat_rate,
  is_generated_vat_account,
  is_reverse_charge_basis_leg,
  reverse_charge_kind_for_supplier_type,
)
from api.common.js_json import js_number
from api.companies.entity_type import template_account_for_form
from api.money import from_double, js_math_round, round_ore_double, to_double

_OUTPUT_VAT_PREFIX = re.compile(r"26[123]")


def _engine_round(n: float) -> float:
  """The engine's öre rounding, `Math.round(n * 100) / 100`. Deliberately not roundOre: roundOre rounds exact-half
  floats (8.62 * 0.25 = 2.155) up where this plain form rounds them down, and the prefill must match the engine."""
  return js_math_round(n * 100) / 100


def _to_fixed_2(x: float) -> str:
  """JS `Number.prototype.toFixed(2)`: the double's exact value rounded half up to 2 decimals (the larger n on a
  tie), the sign written separately; -0 prints as 0.00, |x| >= 1e21 as String(x)."""
  if not math.isfinite(x) or abs(x) >= 1e21:
    return js_number(x)
  text_ = str(Decimal(abs(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
  return f"-{text_}" if x < 0 else text_


def _num(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _line(side: str, account: str, amount: float, *, settlement: bool = False) -> dict[str, Any]:
  """A proposal line; the amount leaves as Decimal (the double's shortest digits)."""
  line: dict[str, Any] = {"side": side, "account": account, "amount": from_double(amount)}
  if settlement:
    line["settlement"] = True
  return line


def resolve_template_accounts_for_entity(template: Mapping[str, Any], entity_type: str | None) -> dict[str, str | None]:
  """A static template's accounts for the company's entity type, the substitution build_mapping_result_from_template
  makes before booking: {debitAccount, creditAccount}."""
  if not entity_type:
    return {"debitAccount": template.get("debit_account"), "creditAccount": template.get("credit_account")}
  return {
    "debitAccount": template_account_for_form(entity_type, template.get("debit_account"), template.get("debit_account_ab")),  # type: ignore[arg-type]
    "creditAccount": template_account_for_form(entity_type, template.get("credit_account"), template.get("credit_account_ab")),  # type: ignore[arg-type]
  }


def compute_proposal_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """The concrete verifikat lines a proposal amounts to: what the engine books for it, as display/prefill lines."""
  lines = _compute_rate_lines(input_)
  vat_amount_sek = input_.get("vatAmountSek")
  return apply_vat_amount_to_lines(lines, to_double(vat_amount_sek), to_double(input_["amount"]) < 0) if vat_amount_sek is not None else lines


def apply_vat_amount_to_lines(lines: list[dict[str, Any]], vat_amount_sek: float, is_expense: bool) -> list[dict[str, Any]]:
  """Replace the rate-based VAT leg with the underlag's moms and let the net leg absorb the difference, as the server's
  applyVatAmountOverride: ingående 264x (not 2645) on a purchase, utgående 261x-263x on a sale. Lines without such a
  leg, or where the net would not stay positive, come back unchanged."""
  if not math.isfinite(vat_amount_sek) or vat_amount_sek <= 0:
    return lines
  side = "debet" if is_expense else "kredit"

  def is_vat_leg(line: Mapping[str, Any]) -> bool:
    if is_expense:
      return line["side"] == "debet" and line["account"].startswith("264") and line["account"] != "2645"
    return line["side"] == "kredit" and _OUTPUT_VAT_PREFIX.match(line["account"]) is not None

  vat_idx = next((i for i, line in enumerate(lines) if is_vat_leg(line)), -1)
  if vat_idx < 0:
    return lines
  net_idx = -1
  for i, line in enumerate(lines):
    if i == vat_idx or line["side"] != side or line.get("settlement") or line["account"].startswith("26"):
      continue
    if net_idx < 0 or to_double(line["amount"]) > to_double(lines[net_idx]["amount"]):
      net_idx = i
  if net_idx < 0:
    return lines
  vat = _engine_round(vat_amount_sek)
  net = _engine_round(to_double(lines[net_idx]["amount"]) + to_double(lines[vat_idx]["amount"]) - vat)
  if net <= 0:
    return lines
  return [
    {**line, "amount": from_double(vat)} if i == vat_idx else {**line, "amount": from_double(net)} if i == net_idx else line for i, line in enumerate(lines)
  ]


def _reverse_charge_proposal_lines(*, base: float, kind: Any, basis_base: float, rate: float | None = None, mirror: bool = False) -> list[dict[str, Any]]:
  """The engine's complete reverse-charge set as proposal lines; `mirror` flips every side (a refund matched against
  an expense-learned pair)."""
  out: list[dict[str, Any]] = []
  for line in generate_reverse_charge_purchase_lines(base=base, kind=kind, rate=rate, basis_base=basis_base):
    is_debit = to_double(line["debit_amount"]) > 0
    out.append(
      _line("debet" if is_debit != mirror else "kredit", line["account_number"], to_double(line["debit_amount"] if is_debit else line["credit_amount"]))
    )
  return out


def _compute_rate_lines(input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  amount = to_double(input_["amount"])
  amount_sek = _num(input_.get("amountSek"))
  category = input_.get("category")
  vat_treatment = input_.get("vatTreatment")
  reverse_charge_kind = input_.get("reverseChargeKind")
  account_override = input_.get("accountOverride")
  # Destructuring defaults apply to undefined only (None here).
  entity_type = input_["entityType"] if input_.get("entityType") is not None else "enskild_firma"
  template_debit_account = input_.get("templateDebitAccount")
  template_credit_account = input_.get("templateCreditAccount")
  template_vat_rate = _num(input_.get("templateVatRate"))
  template_vat_treatment = input_.get("templateVatTreatment")
  template_supplier_type = input_.get("templateSupplierType")
  counterparty_legacy = input_.get("counterpartyLegacy")
  line_pattern: Sequence[Mapping[str, Any]] | None = input_.get("linePattern")
  settlement_account = input_["settlementAccount"] if input_.get("settlementAccount") is not None else "1930"

  result: list[dict[str, Any]] = []
  # Sign from `amount` (income vs expense), magnitude from the SEK equivalent.
  abs_amount = abs(amount_sek if amount_sek is not None else amount)
  is_income = amount > 0

  # ---- Multi-line counterparty template (buildMultiLineMappingResult) ----
  if line_pattern:
    learned = pattern_direction(line_pattern)
    mirror = (learned == "expense" and is_income) or (learned == "income" and not is_income)

    def side(s: str) -> str:
      effective = ("credit" if s == "debit" else "debit") if mirror else s
      return "debet" if effective == "debit" else "kredit"

    # The money leg books on the learned legacy pair's account (credit for an expense, debit for an income, swapped
    # under mirror), falling back to the swappable 1930 default as the engine's `|| '1930'`.
    pattern_settlement_account = (template_debit_account if is_income != mirror else template_credit_account) or settlement_account
    result.append(_line("debet" if is_income else "kredit", pattern_settlement_account, abs_amount, settlement=True))

    # VAT lines first (from rate, exact).
    total_vat = 0.0
    for entry in line_pattern:
      entry_rate = _num(entry.get("vat_rate"))
      if entry.get("type") == "vat" and entry_rate:
        vat_amt = _engine_round(abs_amount * entry_rate / (1 + entry_rate))
        total_vat += vat_amt
        result.append(_line(side(entry["side"]), entry["account"], vat_amt))

    # Business/tax lines (from ratio against the non-VAT amount).
    non_vat_amt = _engine_round(abs_amount - total_vat)
    allocated = 0.0
    for entry in line_pattern:
      # `entry.ratio !== undefined`: a null ratio multiplies as 0.
      if entry.get("type") in ("business", "tax") and "ratio" in entry:
        amt = _engine_round(non_vat_amt * (0.0 if entry["ratio"] is None else to_double(entry["ratio"])))
        allocated += amt
        result.append(_line(side(entry["side"]), entry["account"], amt))

    # Rounding difference to 3740 (#1898): under-allocation on the mirrored business side, over-allocation opposite.
    total_allocated = _engine_round(total_vat + allocated)
    diff = _engine_round(abs_amount - total_allocated)
    if diff != 0:
      business_side = next((e["side"] for e in line_pattern if e.get("type") == "business"), None) or "credit"
      effective_business_side = side(business_side)
      rounding_side = effective_business_side if diff > 0 else ("kredit" if effective_business_side == "debet" else "debet")
      result.append(_line(rounding_side, "3740", abs(diff)))
    return result

  # ---- Legacy single-pair counterparty template ----
  if counterparty_legacy and template_debit_account and template_credit_account:
    treatment = template_vat_treatment
    learned = legacy_template_direction(template_debit_account, template_credit_account)
    mismatch = (learned == "expense" and is_income) or (learned == "income" and not is_income)
    basis_base = 0.0 if cost_account_reports_rc_basis(template_debit_account) else abs_amount

    if not mismatch:
      if not is_income:
        if treatment == "reverse_charge":
          result.append(_line("debet", template_debit_account, abs_amount))
          result.append(_line("kredit", template_credit_account, abs_amount, settlement=True))
          result.extend(_reverse_charge_proposal_lines(base=abs_amount, kind=DEFAULT_REVERSE_CHARGE_KIND, basis_base=basis_base))
        else:
          vat_rate = get_vat_rate(treatment) if treatment else 0.0
          vat_amt = _engine_round(abs_amount * vat_rate / (1 + vat_rate)) if vat_rate > 0 else 0.0
          net_amt = _engine_round(abs_amount - vat_amt) if vat_amt > 0 else abs_amount
          result.append(_line("debet", template_debit_account, net_amt))
          if vat_amt > 0:
            result.append(_line("debet", "2641", vat_amt))
          result.append(_line("kredit", template_credit_account, abs_amount, settlement=True))
      else:
        # Income: the legacy path emits no VAT lines (VAT is gated on isExpense server-side).
        result.append(_line("debet", template_debit_account, abs_amount, settlement=True))
        result.append(_line("kredit", template_credit_account, abs_amount))
      return result

    # Sign mismatch: accounts swap sides (buildLegacyMismatchResult).
    if is_income:
      if treatment == "reverse_charge":
        result.append(_line("debet", template_credit_account, abs_amount, settlement=True))
        result.append(_line("kredit", template_debit_account, abs_amount))
        result.extend(_reverse_charge_proposal_lines(base=abs_amount, kind=DEFAULT_REVERSE_CHARGE_KIND, basis_base=basis_base, mirror=True))
      else:
        vat_rate = get_vat_rate(treatment) if treatment else 0.0
        vat_amt = _engine_round(abs_amount * vat_rate / (1 + vat_rate)) if vat_rate > 0 else 0.0
        net_amt = _engine_round(abs_amount - vat_amt) if vat_amt > 0 else abs_amount
        result.append(_line("debet", template_credit_account, abs_amount, settlement=True))
        result.append(_line("kredit", template_debit_account, net_amt))
        if vat_amt > 0:
          result.append(_line("kredit", "2641", vat_amt))
    else:
      # Outgoing repayment against an income-learned pair: gross both ways, no VAT legs.
      result.append(_line("debet", template_credit_account, abs_amount))
      result.append(_line("kredit", template_debit_account, abs_amount, settlement=True))
    return result

  # ---- Static template (buildMappingResultFromTemplate) ----
  if template_debit_account and template_credit_account:
    vat_rate = template_vat_rate if template_vat_rate is not None else 0.0
    vat_amt = gross_vat(abs_amount, vat_rate)
    net_amt = _engine_round(abs_amount - vat_amt) if vat_amt > 0 else abs_amount
    is_reverse_charge = template_vat_treatment == "reverse_charge" and not is_income

    if is_income:
      result.append(_line("debet", template_debit_account, abs_amount, settlement=True))
      result.append(_line("kredit", template_credit_account, net_amt))
      if vat_amt > 0:
        output_vat_account = "2631" if vat_rate == 0.06 else "2621" if vat_rate == 0.12 else "2611"
        result.append(_line("kredit", output_vat_account, vat_amt))
    elif is_reverse_charge:
      result.append(_line("debet", template_debit_account, abs_amount))
      result.append(_line("kredit", template_credit_account, abs_amount, settlement=True))
      result.extend(
        _reverse_charge_proposal_lines(
          base=abs_amount,
          rate=0.25,
          kind=reverse_charge_kind_for_supplier_type(template_supplier_type or "eu_business"),
          basis_base=0.0 if cost_account_reports_rc_basis(template_debit_account) else abs_amount,
        )
      )
    else:
      result.append(_line("debet", template_debit_account, net_amt))
      if vat_amt > 0:
        result.append(_line("debet", "2641", vat_amt))
      result.append(_line("kredit", template_credit_account, abs_amount, settlement=True))
    return result

  # ---- Category-based (incl. AI suggestion) ----
  if not category:
    return result

  resolved_vat = None if vat_treatment == "none" else vat_treatment
  mapping = get_category_account_mapping(category, amount, category != "private", entity_type, resolved_vat)

  # A row with money out debits the business account, money in credits it, whatever the category's own direction: the
  # booking is the category's or its reversal (category_mapping.is_category_reversal).
  business_side, business_account = ("debet", mapping["debitAccount"]) if amount < 0 else ("kredit", mapping["creditAccount"])
  business_account = account_override or business_account
  treatment = mapping["vatTreatment"]
  nature: BankRowNature | None = "expense" if category.startswith("expense_") else "income" if category.startswith("income_") else None
  vat_lines = (
    bank_row_vat_lines(treatment=treatment, abs_sek=abs_amount, nature=nature, reversal=is_category_reversal(category, amount))
    if nature and treatment != "reverse_charge"
    else []
  )
  vat_amt = sum(to_double(line["debit_amount"] + line["credit_amount"]) for line in vat_lines)
  business = _line(business_side, business_account, _engine_round(abs_amount - vat_amt) if vat_lines else abs_amount)
  moms = [_line(business_side, line["account_number"], vat_amt) for line in vat_lines]

  if amount < 0:
    result.extend([business, *moms, _line("kredit", mapping["creditAccount"], abs_amount, settlement=True)])
  else:
    result.extend([_line("debet", mapping["debitAccount"], abs_amount, settlement=True), *moms, business])

  # Reverse charge: the complete set on the final cost account.
  if treatment == "reverse_charge" and books_reverse_charge_purchase(category, amount):
    result.extend(
      _reverse_charge_proposal_lines(
        base=abs_amount,
        kind=reverse_charge_kind or DEFAULT_REVERSE_CHARGE_KIND,
        basis_base=0.0 if cost_account_reports_rc_basis(business_account) else abs_amount,
      )
    )
  return result


def proposal_lines_to_form_lines(lines: Sequence[Mapping[str, Any]], opts: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
  """Computed proposal lines as JournalEntryForm prefill rows.

  opts: settlementAccount (replaces the money leg's account only when it is the literal default '1930', as the
  engine's applySettlementAccount), currency, foreignAmount, exchangeRate (currency metadata on the money leg only),
  businessLineDescription (radtext of the business lines; the money and moms legs get '').
  """
  opts = opts or {}
  settlement_account = opts.get("settlementAccount")
  description = opts.get("businessLineDescription")
  currency_meta = currency.build_currency_metadata(opts.get("currency"), opts.get("foreignAmount"), opts.get("exchangeRate"))

  out: list[dict[str, Any]] = []
  for line in lines:
    amount_str = _to_fixed_2(round_ore_double(to_double(line["amount"])))
    is_settlement = line.get("settlement") is True
    swap_account = is_settlement and line["account"] == "1930" and bool(settlement_account)
    is_business_line = not is_settlement and not is_generated_vat_account(line["account"]) and not is_reverse_charge_basis_leg(line["account"])
    row: dict[str, Any] = {
      "account_number": settlement_account if swap_account and settlement_account else line["account"],
      "debit_amount": amount_str if line["side"] == "debet" else "",
      "credit_amount": amount_str if line["side"] == "kredit" else "",
      "line_description": (description if description is not None else "") if is_business_line else "",
    }
    if is_settlement:
      row.update(currency_meta)
    out.append(row)
  return out


def static_template_to_form_lines(template: Mapping[str, Any], total_amount: Any, entity_type: str | None = None) -> list[dict[str, Any]]:
  """The verifikat a static catalog template books for a total (incl. VAT), as form lines: expense templates as a
  payment out, income templates as money in, a transfer as the template's own debit and credit legs."""
  accounts = resolve_template_accounts_for_entity(template, entity_type)
  abs_ = abs(to_double(total_amount))
  if not (abs_ > 0) or not accounts["debitAccount"] or not accounts["creditAccount"]:
    return []
  if template.get("direction") == "transfer":
    amount = _to_fixed_2(round_ore_double(abs_))
    return [
      {"account_number": accounts["debitAccount"], "debit_amount": amount, "credit_amount": "", "line_description": ""},
      {"account_number": accounts["creditAccount"], "debit_amount": "", "credit_amount": amount, "line_description": ""},
    ]
  lines = compute_proposal_lines(
    {
      "amount": abs_ if template.get("direction") == "income" else -abs_,
      "entityType": entity_type,
      "templateDebitAccount": accounts["debitAccount"],
      "templateCreditAccount": accounts["creditAccount"],
      "templateVatRate": template.get("vat_rate"),
      "templateVatTreatment": template.get("vat_treatment"),
      "templateSupplierType": template.get("reverse_charge_supplier_type"),
    }
  )
  return proposal_lines_to_form_lines(lines)
