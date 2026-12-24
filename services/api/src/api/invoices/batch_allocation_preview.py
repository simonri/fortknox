"""src/lib/invoices/batch-allocation-preview.ts (invoicing.api.03): the verifikat `match_batch_allocate` will post,
computed from the same inputs the RPC reads, before anything is staged or approved.

It mirrors the RPC line for line: the allocations in invoice-id text order, the öresavrundning band (a sub-krona
difference clears the whole remaining off 1510/2440 and lands on 3740), and the cross-currency legs (booked SEK on
1510/2440, the difference on 7960/3960). The bank leg is the caller's `bankAccount`, the settlement account the RPC
books (resolve_settlement_account). The RPC refuses a foreign bank row (BATCH_FOREIGN_CURRENCY), so every row here is
kronor, and a foreign invoice clears what the ledger carries (carried_sek) or its remainder at the rate. A kronor
customer invoice whose issue verifikat booked the öresavrundning clears what 1510 carries on a settlement in full, and
3740 takes only the rest of the öre. A kontantmetoden invoice with no verifikat books the lines it is handed (cashLines,
the RPC's p_cash_lines, batch_cash_method_guard) in place of the 1510 clearing. The request's fee rows follow the
invoices' lines as debits, then the rows from before the company kept its books here (a supplier batch's debt rows as
debits, a customer batch's receivable rows as credits), then the bank leg, which carries them all.

A single invoice gets the single-invoice wording without the invoice number and counterparty the RPC appends; two or
more, or one with a row from before beside it, get "Samlingsbetalning <date>" / "Samlingsinbetalning <date>". Line
descriptions are neutral on purpose (GDPR Art. 25): the RPC writes invoice numbers and supplier names on its own lines,
the preview does not. The pg suites (reconciliation's test_pg_match_batch_preview_parity, bookkeeping's
test_pg_match_batch_allocate_series_description) pin it against the real RPC.

Amounts are computed in the TS's doubles and come back as Decimals.
"""

import math
from collections.abc import Mapping
from typing import Any

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.customer_receivable_lines import customer_receivable_lines
from api.bookkeeping.ledger_carried_sek import cleared_sek
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.ore_rounding import FX_GAIN_ACCOUNT, FX_LOSS_ACCOUNT, booked_ore_rounding, ore_settlement_residual
from api.bookkeeping.payout_fee_lines import payout_bank_amount, payout_fee_lines, payout_fee_total
from api.bookkeeping.supplier_debt_lines import supplier_debt_lines, supplier_debt_total
from api.common.js_json import js_number
from api.currency.currency_utils import is_kronor_currency
from api.money import equal_ore, from_double, round_ore_double, to_double

AR_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "accounts_receivable")
AP_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "accounts_payable")
ORE_ROUNDING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rounding")


def _allocation_sort_key(allocation: Mapping[str, Any]) -> str:
  """`ORDER BY COALESCE(invoice_id, supplier_invoice_id, '')`: plain text order."""
  invoice_id = allocation.get("invoice_id")
  if invoice_id is not None:
    return str(invoice_id)
  supplier_invoice_id = allocation.get("supplier_invoice_id")
  return str(supplier_invoice_id) if supplier_invoice_id is not None else ""


def _usable_rate(rate: Any) -> bool:
  if rate is None or isinstance(rate, bool):
    return False
  value = to_double(rate)
  return math.isfinite(value) and 0 < value < 100000


def _num(value: Any) -> float | None:
  return None if value is None else to_double(value)


def _js_sort_key(key: str) -> list[int]:
  """JS `<` on strings compares UTF-16 code units."""
  return list(key.encode("utf-16-be"))


def build_batch_allocation_preview(input_: Mapping[str, Any]) -> dict[str, Any]:
  """buildBatchAllocationPreview. `input_`: {transaction {amount (signed kronor), date}, bankAccount, allocations
  [{kind, invoice_id?, supplier_invoice_id?, amount}], invoices {id: {currency?, exchange_rate?, remaining_amount?,
  total?, carried_sek?}}, fees? and supplierDebts? / customerReceivables? [{account, amount, description?}], cashLines?
  {customer invoice id: [{account_number, debit_amount, credit_amount}]}}. Returns {entry_date, description, lines
  [{account_number, description, debit, credit}], balanced, fx}. Raises ValueError, with the TS's message, for an empty or
  mixed batch, rows from before on the wrong side, or allocations that net of fees do not meet the row."""
  transaction = input_["transaction"]
  allocations = list(input_["allocations"])
  bank_account = input_["bankAccount"]
  if len(allocations) == 0:
    raise ValueError("allocations must not be empty")
  invoices: Mapping[Any, Mapping[str, Any]] = input_["invoices"]

  def lookup(invoice_id: str) -> Mapping[str, Any] | None:
    found = invoices.get(invoice_id)
    if found is None:
      # Callers key the rows by the id they read back, a UUID or its text.
      for key, value in invoices.items():
        if str(key) == invoice_id:
          return value
    return found

  is_customer = allocations[0]["kind"] == "customer_invoice"
  if any((a["kind"] == "customer_invoice") != is_customer for a in allocations):
    raise ValueError("allocations must all be of one kind")
  tx_abs = abs(to_double(transaction["amount"]))
  total = 0.0
  for allocation in allocations:
    total = total + to_double(allocation["amount"])
  total_allocated = round_ore_double(total)
  fees = payout_fee_lines(input_.get("fees"))
  # The rows from before go with their own side (BATCH_DEBT_SUPPLIER_ONLY, BATCH_RECEIVABLE_CUSTOMER_ONLY).
  if is_customer and input_.get("supplierDebts"):
    raise ValueError("supplier debt rows go with supplier invoices only")
  if not is_customer and input_.get("customerReceivables"):
    raise ValueError("customer receivable rows go with customer invoices only")
  debts = customer_receivable_lines(input_.get("customerReceivables")) if is_customer else supplier_debt_lines(input_.get("supplierDebts"))
  settled = to_double(payout_bank_amount(allocations[0]["kind"], total_allocated, payout_fee_total(fees), supplier_debt_total(debts)))
  # The RPC refuses BATCH_AMOUNT_EXCEEDS_TX / BATCH_AMOUNT_BELOW_TX outside this tolerance.
  if abs(settled - tx_abs) > 0.005:
    raise ValueError(f"allocations net of fees ({js_number(settled)}) must equal the transaction amount ({js_number(tx_abs)})")

  entry_date = str(transaction["date"])[:10]
  ordered = sorted(allocations, key=lambda a: _js_sort_key(_allocation_sort_key(a)))
  noun = "Kundfaktura" if is_customer else "Leverantörsfaktura"
  settlement_account = AR_ACCOUNT if is_customer else AP_ACCOUNT
  lines: list[dict[str, Any]] = []
  fx = "none"

  def push(account_number: str, description: str, debit: float, credit: float) -> None:
    lines.append({"account_number": account_number, "description": description, "debit": debit, "credit": credit})

  # Customer: the receivable is credited. Supplier: the payable is debited.
  def settle(amount: float, description: str) -> None:
    if is_customer:
      push(settlement_account, description, 0.0, amount)
    else:
      push(settlement_account, description, amount, 0.0)

  cash_lines: Mapping[Any, Any] = input_.get("cashLines") or {}
  for index, alloc in enumerate(ordered):
    label = f"{noun} {index + 1} av {len(ordered)}"
    cash = cash_lines.get(str(alloc["invoice_id"])) if is_customer and alloc.get("invoice_id") else None
    if cash is not None:
      for cash_line in cash:
        push(cash_line["account_number"], label, to_double(cash_line["debit_amount"]), to_double(cash_line["credit_amount"]))
      continue
    amount = to_double(alloc["amount"])
    invoice = lookup(_allocation_sort_key(alloc))
    remaining_raw = invoice.get("remaining_amount") if invoice is not None else None
    if remaining_raw is None and invoice is not None:
      remaining_raw = invoice.get("total")
    remaining = _num(remaining_raw)
    invoice_currency = invoice.get("currency") if invoice is not None else None
    carried = invoice.get("carried_sek") if invoice is not None else None

    if is_kronor_currency(invoice_currency):
      if remaining is None:
        settle(amount, label)
        continue
      ore_diff = to_double(ore_settlement_residual(remaining, amount))
      # The öre a customer invoice's issue verifikat already booked: a settlement in full clears what 1510 carries and
      # 3740 takes only the rest, so the rounding is not booked twice. A part payment clears its own kronor.
      settles_in_full = ore_diff != 0 or equal_ore(amount, remaining)
      issue_ore = to_double(booked_ore_rounding(remaining, carried)) if is_customer and settles_in_full else 0.0
      if ore_diff != 0 or issue_ore != 0:
        # Whole-krona settlement of an öre total: clear the full remaining and let 3740 carry the residual. Customer
        # short-paid = Dr 3740, over-paid = Cr 3740; supplier is the mirror.
        settle(round_ore_double(remaining - issue_ore), label)
        residual = round_ore_double(ore_diff - issue_ore)
        debit_side = residual > 0 if is_customer else residual < 0
        if residual != 0:
          push(ORE_ROUNDING_ACCOUNT, "Öresavrundning", abs(residual) if debit_side else 0.0, 0.0 if debit_side else abs(residual))
      else:
        settle(amount, label)
      continue

    # Cross-currency (only reachable with an invoice row): booked at the invoice rate, settled in SEK; the difference
    # is a kursvinst or kursförlust.
    invoice = invoice or {}
    currency_label = f"{label} ({invoice_currency})"
    if remaining is None or not _usable_rate(invoice.get("exchange_rate")):
      fx = "computed_at_commit"
      settle(amount, currency_label)
      continue
    if fx == "none":
      fx = "included"
    booked_sek = to_double(cleared_sek(amount=remaining, remaining=remaining, carried=carried, rate=invoice["exchange_rate"]))
    fx_diff = round_ore_double(booked_sek - amount)
    settle(booked_sek, currency_label)
    if abs(fx_diff) > 0.005:
      # Customer: booked more than received = loss (Dr 7960), else gain (Cr 3960). Supplier: the mirror.
      loss = fx_diff > 0 if is_customer else fx_diff < 0
      if loss:
        push(FX_LOSS_ACCOUNT, "Valutakursförlust", abs(fx_diff), 0.0)
      else:
        push(FX_GAIN_ACCOUNT, "Valutakursvinst", 0.0, abs(fx_diff))

  # A fee is a cost on both sides: withheld from a payout, or added to a payment.
  for fee in fees:
    push(fee["account"], fee["description"], to_double(fee["amount"]), 0.0)
  # The rows from before, after the fees: the supplier debt a debit on its 244x skuld, the customer receivable a credit on
  # its 151x fordran.
  for debt in debts:
    debt_amount = to_double(debt["amount"])
    push(debt["account"], debt["description"], 0.0 if is_customer else debt_amount, debt_amount if is_customer else 0.0)

  if is_customer:
    push(bank_account, f"Inbetalning {entry_date}", tx_abs, 0.0)
  else:
    push(bank_account, f"Utbetalning {entry_date}", 0.0, tx_abs)

  # One invoice: the RPC appends "<number>, <counterparty>" to this wording; the preview leaves both out. One invoice
  # with a row from before beside it is a samlingsbetalning or samlingsinbetalning, as in the RPC.
  single_invoice_description = "Inbetalning kundfaktura" if is_customer else "Utbetalning leverantörsfaktura"
  batch_description = f"{'Samlingsinbetalning' if is_customer else 'Samlingsbetalning'} {entry_date}"

  return {
    "entry_date": entry_date,
    "description": single_invoice_description if len(ordered) == 1 and len(debts) == 0 else batch_description,
    "lines": [{**line, "debit": from_double(line["debit"]), "credit": from_double(line["credit"])} for line in lines],
    "balanced": line_balance([{"debit_amount": line["debit"], "credit_amount": line["credit"]} for line in lines]).difference == 0,
    "fx": fx,
  }
