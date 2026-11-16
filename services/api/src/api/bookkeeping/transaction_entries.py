"""Journal entry lines for a bank transaction (port of lib/bookkeeping/transaction-entries.ts, in part).

Ported early by bookkeeping.api.04: buildTransactionEntryLines, which the category-mapping and counterparty-template
tests book their MappingResults through. createTransactionJournalEntry, findEarliestFiscalPeriod and
buildDomesticExpenseLines stay with bookkeeping.api.08.

Amounts compute in the TS's doubles (to_double in, js_math_round / round_ore_double for its rounding) and leave as
Decimal (from_double), as the engine's CreateJournalEntryLineInput carries them. A line whose TS `dimensions` was
undefined has no `dimensions` key.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.accounts import service as currency
from api.bookkeeping.service import InvalidMappingResultError
from api.dimensions import service as dimensions
from api.money import from_double, js_math_round, round_ore_double, to_double


def _with_dimensions(line: dict[str, Any], bag: dict[str, str] | None) -> dict[str, Any]:
  if bag is not None:
    line["dimensions"] = bag
  return line


def _d(x: float) -> Decimal:
  return from_double(float(x))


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
  abs_amount = abs(
    to_double(currency.resolve_sek_amount(transaction["amount"], transaction.get("amount_sek"), tx_currency, transaction.get("exchange_rate")))
  )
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
      lines.append(
        settlement({"account_number": settlement_account, "debit_amount": 0, "credit_amount": total, "line_description": description})
      )
    else:
      lines.append(
        settlement({"account_number": settlement_account, "debit_amount": total, "credit_amount": 0, "line_description": description})
      )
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
      # Expense account gets the net amount (total minus VAT if applicable).
      vat_debit = 0.0
      for line in vat_lines:
        debit = to_double(line["debit_amount"])
        if debit > 0 and line["account_number"] == "2641":
          vat_debit += debit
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
      vat_sum = 0.0
      for line in vat_lines:
        vat_sum = vat_sum + to_double(line["credit_amount"]) - to_double(line["debit_amount"])
      vat_credit = round_ore_double(vat_sum)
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
