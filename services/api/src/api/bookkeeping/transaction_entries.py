"""Journal entries for a bank transaction (port of lib/bookkeeping/transaction-entries.ts).

buildTransactionEntryLines was ported early by bookkeeping.api.04 (the category-mapping and counterparty-template
tests book their MappingResults through it); createTransactionJournalEntry (with the pre-FY clamp and its
findEarliestFiscalPeriod) and buildDomesticExpenseLines by bookkeeping.api.08.

Amounts compute in the TS's doubles (to_double in, js_math_round / round_ore_double for its rounding) and leave as
Decimal (from_double), as the engine's CreateJournalEntryLineInput carries them. A line whose TS `dimensions` was
undefined has no `dimensions` key.
"""

import datetime as dt
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import engine
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.service import InvalidMappingResultError
from api.bookkeeping.vat_entries import extract_net_amount, extract_vat_amount
from api.common.js_error import js_slice
from api.common.js_json import js_number
from api.common.zod import js_trim
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, round_ore_double, to_double

log = structlog.get_logger("transaction-entries")


def _with_dimensions(line: dict[str, Any], bag: dict[str, str] | None) -> dict[str, Any]:
  if bag is not None:
    line["dimensions"] = bag
  return line


def _d(x: float) -> Decimal:
  return from_double(float(x))


def _vat_beside_business_line(vat_lines: list[Mapping[str, Any]], business_side: Literal["debit", "credit"]) -> float:
  """What the moms lines take out of the business line: their net on the business line's own side. Ingående moms on a
  purchase and utgående moms taken back on a refund to a customer are debits beside a debited business line; utgående
  moms on a sale and ingående moms taken back on a refund from a supplier are credits beside a credited one. A
  reverse-charge set has legs on both sides and nets to zero, so the business line keeps the gross. Ported early by
  bookkeeping.delta.18 with the category mapping that books a refund's moms; the rest of the file is delta.22's."""
  total = 0.0
  for line in vat_lines:
    debit, credit = to_double(line["debit_amount"]), to_double(line["credit_amount"])
    total = total + (debit - credit if business_side == "debit" else credit - debit)
  return round_ore_double(total)


def build_transaction_entry_lines(transaction: Mapping[str, Any], mapping_result: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Build the journal entry lines for a bank transaction from a mapping engine result. Single source of truth for the
  gross->net split: the expense account gets the amount net of deductible input VAT while the bank line stays gross.

  Standard expense (domestic purchase with 25% VAT): D 5xxx/6xxx net, D 2641 VAT, K 1930 total. Without VAT
  deduction: D expense total, K 1930 total. Private: D 2013 total, K 1930 total. EU reverse charge: D expense total,
  D 2645 / K 2614 fiktiv VAT, K 1930 total. Income: D 1930 total, K 3xxx (net) and the output VAT.
  """
  debit_account = mapping_result.get("debit_account")
  credit_account = mapping_result.get("credit_account")
  if not debit_account or not credit_account:
    raise InvalidMappingResultError(debit_account, credit_account)

  amount = to_double(transaction["amount"])
  tx_currency = transaction.get("currency")
  abs_amount = abs(to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), tx_currency, transaction.get("exchange_rate"))))
  is_expense = amount < 0
  is_foreign = tx_currency != "SEK"
  currency_meta = currency.build_currency_metadata(tx_currency, _d(abs(amount)) if is_foreign else None, transaction.get("exchange_rate"))
  description = transaction.get("description")
  lines: list[dict[str, Any]] = []
  # Dimensions PR7: the bag tags the business (expense/revenue) lines only: bank/settlement and VAT lines stay
  # untagged. The private path books to a balance account (2013/2893): never tagged.
  business_dimensions = dimensions.coerce_dimensions_bag(mapping_result.get("dimensions"))

  def business_line(line: dict[str, Any]) -> dict[str, Any]:
    return _with_dimensions(line, business_dimensions)

  def settlement(line: dict[str, Any]) -> dict[str, Any]:
    return {**line, **currency_meta} if is_foreign else line

  # Multi-line pattern path: every line keeps the pattern's own learned bag, and the lines the pattern marks as
  # business also take the caller's explicit bag, which wins per key.
  def pattern_line(line: Mapping[str, Any]) -> dict[str, Any]:
    own = dimensions.coerce_dimensions_bag(line.get("dimensions"))
    bag = dimensions.merge_dimension_bags(own, business_dimensions) if line.get("business_line") else own
    return _with_dimensions(
      {
        "account_number": line["account_number"],
        "debit_amount": line["debit_amount"],
        "credit_amount": line["credit_amount"],
        "line_description": line.get("description") or description,
      },
      bag,
    )

  vat_lines: list[Mapping[str, Any]] = list(mapping_result.get("vat_lines") or [])
  total = _d(abs_amount)

  if mapping_result.get("default_private"):
    # Private expense: use the entity-specific account from the mapping result.
    lines.append({"account_number": debit_account, "debit_amount": total, "credit_amount": 0, "line_description": f"Privat: {description}"})
    lines.append({"account_number": credit_account or "1930", "debit_amount": 0, "credit_amount": total, "line_description": description})
  elif mapping_result.get("all_lines_complete"):
    # Multi-line pattern: vat_lines contains ALL non-settlement lines with correct amounts; the settlement line is the
    # full amount on the appropriate side.
    settlement_account = (credit_account or "1930") if is_expense else (debit_account or "1930")
    if is_expense:
      lines.extend(pattern_line(line) for line in vat_lines)
      lines.append(settlement({"account_number": settlement_account, "debit_amount": 0, "credit_amount": total, "line_description": description}))
    else:
      lines.append(settlement({"account_number": settlement_account, "debit_amount": total, "credit_amount": 0, "line_description": description}))
      lines.extend(pattern_line(line) for line in vat_lines)
  elif is_expense:
    # Business expense (legacy single debit/credit path).
    bank = credit_account or "1930"
    if vat_lines:
      # Has VAT handling (reverse charge or input VAT).
      for vat_line in vat_lines:
        lines.append(
          {
            "account_number": vat_line["account_number"],
            "debit_amount": vat_line["debit_amount"],
            "credit_amount": vat_line["credit_amount"],
            "line_description": vat_line.get("description"),
          }
        )
      # The business account gets the net amount (total minus the moms beside it): ingående moms on 2641 for a purchase,
      # utgående moms taken back on 26x1 for a refund to a customer.
      vat_debit = _vat_beside_business_line(vat_lines, "debit")
      net_amount = js_math_round((abs_amount - vat_debit) * 100) / 100
      lines.append(business_line({"account_number": debit_account, "debit_amount": _d(net_amount), "credit_amount": 0, "line_description": description}))
    else:
      lines.append(business_line({"account_number": debit_account, "debit_amount": total, "credit_amount": 0, "line_description": description}))
    lines.append(settlement({"account_number": bank, "debit_amount": 0, "credit_amount": total, "line_description": description}))
  else:
    # Income (legacy single debit/credit path).
    bank = debit_account or "1930"
    if vat_lines:
      # Net the credits against any debit VAT legs: a mirrored reverse-charge refund carries a credit 2645 + debit 2614
      # pair that nets to zero, so the business line keeps the gross amount.
      vat_credit = _vat_beside_business_line(vat_lines, "credit")
      net_amount = js_math_round((abs_amount - vat_credit) * 100) / 100
      lines.append(settlement({"account_number": bank, "debit_amount": total, "credit_amount": 0, "line_description": description}))
      lines.append(business_line({"account_number": credit_account, "debit_amount": 0, "credit_amount": _d(net_amount), "line_description": description}))
      for vat_line in vat_lines:
        lines.append(
          {
            "account_number": vat_line["account_number"],
            "debit_amount": vat_line["debit_amount"],
            "credit_amount": vat_line["credit_amount"],
            "line_description": vat_line.get("description"),
          }
        )
    else:
      # No VAT (a company that is not VAT-registered, or VAT-exempt income): simple two-line entry.
      lines.append(settlement({"account_number": bank, "debit_amount": total, "credit_amount": 0, "line_description": description}))
      lines.append(business_line({"account_number": credit_account, "debit_amount": 0, "credit_amount": total, "line_description": description}))

  return lines


async def _find_earliest_fiscal_period(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  """findEarliestFiscalPeriod: the company's earliest fiscal period (closed or not), {id, period_start, is_closed,
  locked_at} with period_start as its ISO date; None when it has none or the read fails (the TS ignored the error)."""
  try:
    async with session.begin_nested():
      row = (
        (
          await session.execute(
            text("SELECT id, period_start, is_closed, locked_at FROM fiscal_periods WHERE company_id = :c ORDER BY period_start ASC LIMIT 1"),
            {"c": str(company_id)},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError:
    return None
  if row is None:
    return None
  return {"id": str(row["id"]), "period_start": _iso_date(row["period_start"]), "is_closed": row["is_closed"], "locked_at": row["locked_at"]}


def _iso_date(value: Any) -> str:
  return value.isoformat() if isinstance(value, dt.date) else str(value)


async def create_transaction_journal_entry(
  session: AsyncSession,
  company_id: UUID | str,
  user_id: UUID | str,
  transaction: Mapping[str, Any],
  mapping_result: Mapping[str, Any],
  notes: str | None = None,
) -> dict[str, Any] | None:
  """createTransactionJournalEntry: the verifikat of a bank transaction from a mapping-engine result
  (source_type bank_transaction), lines from build_transaction_entry_lines.

  `notes` is audit text appended to the verifikationstext (representation deltagare and syfte). A date before the
  company's first räkenskapsår (the aktiekapital deposit paid in before registration) books on that year's first day,
  when it is open and unlocked, with the real date in the text (BFL 5 kap 7 §); any other date without an open period
  gives None. The transaction's cash account may carry its own verifikationsserie.
  """
  # Lines first: a broken mapping raises InvalidMappingResultError before any period lookup.
  lines = build_transaction_entry_lines(transaction, mapping_result)
  transaction_date = _iso_date(transaction["date"])

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, transaction_date)
  entry_date = transaction_date
  pre_fy_note: str | None = None

  if not fiscal_period_id:
    # Pre-FY clamp (#1825): only strictly before the earliest period, and only when that period is open and unlocked.
    earliest = await _find_earliest_fiscal_period(session, company_id)
    if earliest and transaction_date < earliest["period_start"] and not earliest["is_closed"] and not earliest["locked_at"]:
      fiscal_period_id = earliest["id"]
      entry_date = earliest["period_start"]
      pre_fy_note = f"Affärshändelse {transaction_date}, bokförd på räkenskapsårets första dag"
    else:
      log.warning("No open fiscal period found for transaction date:", date=transaction_date)
      return None

  # The description IS the BFL audit field: the bank text and the notes joined with a middle dot.
  trimmed_notes = js_trim(notes) if notes is not None else None
  base_description = js_trim(transaction.get("description") or "")
  extra_parts = [part for part in (trimmed_notes, pre_fy_note) if part]
  composed_description = js_slice(" · ".join(part for part in (base_description, *extra_parts) if part), 500) if extra_parts else base_description

  # The transaction's bank account may carry its own verifikationsserie; None lets the engine use the per-type
  # default.
  voucher_series = await resolve_cash_account_voucher_series(session, company_id, transaction.get("cash_account_id"))

  amount = to_double(transaction["amount"])
  settlement_account = mapping_result["credit_account"] if amount < 0 else mapping_result["debit_account"]
  input_: dict[str, Any] = {
    "fiscal_period_id": fiscal_period_id,
    "entry_date": entry_date,
    "description": composed_description,
    "source_type": "bank_transaction",
    "source_id": transaction["id"],
    "bank_booking_context": [bank_booking_context(dict(transaction), settlement_account)],
    "lines": lines,
  }
  if voucher_series:
    input_["voucher_series"] = voucher_series
  return await engine.create_journal_entry(session, company_id, user_id, input_)


def build_domestic_expense_lines(
  amount: Any, expense_account: str, description: str, vat_rate: float = 0.25, bank_account: str = "1930"
) -> list[dict[str, Any]]:
  """buildDomesticExpenseLines: a domestic expense with input VAT deduction (D expense net / D 2641 VAT / K bank
  gross); two lines at rate 0."""
  abs_amount = abs(to_double(amount))
  if vat_rate > 0:
    vat_amount = extract_vat_amount(abs_amount, vat_rate)
    net_amount = extract_net_amount(abs_amount, vat_rate)
    return [
      {"account_number": expense_account, "debit_amount": _d(net_amount), "credit_amount": Decimal(0), "line_description": description},
      {
        "account_number": "2641",
        "debit_amount": _d(vat_amount),
        "credit_amount": Decimal(0),
        "line_description": f"Ingående moms {js_number(vat_rate * 100)}%",
      },
      {"account_number": bank_account, "debit_amount": Decimal(0), "credit_amount": _d(abs_amount), "line_description": description},
    ]
  return [
    {"account_number": expense_account, "debit_amount": _d(abs_amount), "credit_amount": Decimal(0), "line_description": description},
    {"account_number": bank_account, "debit_amount": Decimal(0), "credit_amount": _d(abs_amount), "line_description": description},
  ]
