"""src/lib/invoices/batch-allocation-preview.ts (invoicing.api.03): the verifikat `match_batch_allocate` will post,
computed from the same inputs the RPC reads, before anything is staged or approved.

It mirrors the RPC line for line: the allocations in invoice-id text order, the öresavrundning band (a sub-krona
difference clears the whole remaining off 1510/2440 and lands on 3740), and the cross-currency legs (booked SEK on
1510/2440, the difference on 7960/3960). The bank leg is the caller's `bankAccount`, the settlement account the RPC
books (resolve_settlement_account). A single invoice gets the single-invoice wording without the invoice number and
counterparty the RPC appends; two or more get "Samlingsbetalning <date>". Line descriptions are neutral on purpose
(GDPR Art. 25): the RPC writes invoice numbers and supplier names on its own lines, the preview does not. The
pg suites (reconciliation's test_pg_match_batch_preview_parity, bookkeeping's
test_pg_match_batch_allocate_series_description) pin it against the real RPC.

Amounts are computed in the TS's doubles and come back as Decimals.
"""

import math
from collections.abc import Mapping
from typing import Any

from api.common.js_json import js_number
from api.money import from_double, round_ore_double, to_double

AR_ACCOUNT = "1510"
AP_ACCOUNT = "2440"
ORE_ROUNDING_ACCOUNT = "3740"
FX_LOSS_ACCOUNT = "7960"
FX_GAIN_ACCOUNT = "3960"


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
  """buildBatchAllocationPreview. `input_`: {transaction {amount (signed), currency, date}, bankAccount, allocations
  [{kind, invoice_id?, supplier_invoice_id?, amount}], invoices {id: {currency?, exchange_rate?, remaining_amount?,
  total?}}}. Returns {entry_date, description, lines [{account_number, description, debit, credit}], balanced, fx}.
  Raises ValueError, with the TS's message, for an empty or mixed batch or allocations that do not sum to the row."""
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
  # The RPC refuses BATCH_AMOUNT_EXCEEDS_TX / BATCH_AMOUNT_BELOW_TX outside this tolerance.
  if abs(total_allocated - tx_abs) > 0.005:
    raise ValueError(f"allocations sum ({js_number(total_allocated)}) must equal the transaction amount ({js_number(tx_abs)})")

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

  for index, alloc in enumerate(ordered):
    label = f"{noun} {index + 1} av {len(ordered)}"
    amount = to_double(alloc["amount"])
    invoice = lookup(_allocation_sort_key(alloc))
    remaining_raw = invoice.get("remaining_amount") if invoice is not None else None
    if remaining_raw is None and invoice is not None:
      remaining_raw = invoice.get("total")
    remaining = _num(remaining_raw)
    invoice_currency = invoice.get("currency") if invoice is not None else None
    same_currency = not invoice_currency or invoice_currency == transaction["currency"]

    if same_currency:
      if remaining is None:
        settle(amount, label)
        continue
      ore_diff = round_ore_double(remaining - amount)
      if ore_diff != 0 and abs(ore_diff) < 1.0:
        # Whole-krona settlement of an öre total: clear the full remaining and let 3740 carry the residual. Customer
        # short-paid = Dr 3740, over-paid = Cr 3740; supplier is the mirror.
        settle(round_ore_double(remaining), label)
        debit_side = ore_diff > 0 if is_customer else ore_diff < 0
        push(ORE_ROUNDING_ACCOUNT, "Öresavrundning", abs(ore_diff) if debit_side else 0.0, 0.0 if debit_side else abs(ore_diff))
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
    booked_sek = round_ore_double(remaining * to_double(invoice["exchange_rate"]))
    fx_diff = round_ore_double(booked_sek - amount)
    settle(booked_sek, currency_label)
    if abs(fx_diff) > 0.005:
      # Customer: booked more than received = loss (Dr 7960), else gain (Cr 3960). Supplier: the mirror.
      loss = fx_diff > 0 if is_customer else fx_diff < 0
      if loss:
        push(FX_LOSS_ACCOUNT, "Valutakursförlust", abs(fx_diff), 0.0)
      else:
        push(FX_GAIN_ACCOUNT, "Valutakursvinst", 0.0, abs(fx_diff))

  if is_customer:
    push(bank_account, f"Inbetalning {entry_date}", tx_abs, 0.0)
  else:
    push(bank_account, f"Utbetalning {entry_date}", 0.0, tx_abs)

  total_debit = 0.0
  total_credit = 0.0
  for line in lines:
    total_debit = total_debit + line["debit"]
    total_credit = total_credit + line["credit"]
  total_debit = round_ore_double(total_debit)
  total_credit = round_ore_double(total_credit)

  # One invoice: the RPC appends "<number>, <counterparty>" to this wording; the preview leaves both out.
  single_invoice_description = "Inbetalning kundfaktura" if is_customer else "Utbetalning leverantörsfaktura"
  batch_description = f"{'Samlingsinbetalning' if is_customer else 'Samlingsbetalning'} {entry_date}"

  return {
    "entry_date": entry_date,
    "description": single_invoice_description if len(ordered) == 1 else batch_description,
    "lines": [{**line, "debit": from_double(line["debit"]), "credit": from_double(line["credit"])} for line in lines],
    "balanced": abs(total_debit - total_credit) < 0.005,
    "fx": fx,
  }
