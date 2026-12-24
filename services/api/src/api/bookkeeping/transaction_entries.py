"""Journal entries for a bank transaction (port of lib/bookkeeping/transaction-entries.ts).

The entry goes through the posting port, which hands the engine the input unchanged and, while POSTING_EVENTS is on,
records transaction_business_event first, built from the doors' `businessEvent` option.

Amounts compute in the TS's doubles (to_double in, js_math_round / round_ore_double for its rounding) and leave as
Decimal (from_double), as the engine's CreateJournalEntryLineInput carries them. A line whose TS `dimensions` was
undefined has no `dimensions` key.
"""

import datetime as dt
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts import service as currency
from api.bookkeeping import engine, posting_port
from api.bookkeeping.cash_account_voucher_series import resolve_cash_account_voucher_series
from api.bookkeeping.invoice_entries import bank_booking_context
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.posting_categories import category_for_transaction_category
from api.bookkeeping.service import InvalidMappingResultError, TransactionLinesNotBalancedError, TransactionMissingSekValueError
from api.common.js_error import js_slice
from api.common.shared_types import TransactionCategory
from api.common.zod import js_trim
from api.currency.currency_utils import resolve_sek_amount_or_null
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
  reverse-charge set has legs on both sides and nets to zero, so the business line keeps the gross."""
  total = 0.0
  for line in vat_lines:
    debit, credit = to_double(line["debit_amount"]), to_double(line["credit_amount"])
    total = total + (debit - credit if business_side == "debit" else credit - debit)
  return round_ore_double(total)


def build_transaction_entry_lines(transaction: Mapping[str, Any], mapping_result: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Build the journal entry lines for a bank transaction from a mapping engine result. Single source of truth for the
  gross->net split: the expense account gets the amount net of deductible input VAT while the bank line stays gross.
  Used by the commit and by the staged categorization preview, so the lines a user approves are the lines posted.
  Lines that do not balance are never returned: TransactionLinesNotBalancedError.

  Standard expense (domestic purchase with 25% VAT): D 5xxx/6xxx net, D 2641 VAT, K 1930 total. Without VAT
  deduction: D expense total, K 1930 total. Private: D 2013 total, K 1930 total. EU reverse charge: D expense total,
  D 2645 / K 2614 fiktiv VAT, K 1930 total. Income: D 1930 total, K 3xxx (net) and the output VAT.

  Refunds (a row against its category's direction) use the same accounts on the opposite sides, the bank line still on
  the side the money moved. To a customer: D 3xxx net, D 26x1 VAT, K 1930 total. From a supplier: D 1930 total,
  K 5xxx/6xxx net, K 2641 VAT.
  """
  debit_account = mapping_result.get("debit_account")
  credit_account = mapping_result.get("credit_account")
  if not debit_account or not credit_account:
    raise InvalidMappingResultError(debit_account, credit_account)

  amount = to_double(transaction["amount"])
  tx_currency = transaction.get("currency")
  # Strict ladder: a foreign row with neither amount_sek nor exchange_rate has no SEK value, and the lenient resolver
  # would book the foreign number as kronor (100 CAD as 100 kr). Every categorize preview and commit builds its lines
  # here, so refusing here refuses them all.
  sek_amount = resolve_sek_amount_or_null(transaction["amount"], transaction.get("amount_sek"), tx_currency, transaction.get("exchange_rate"))
  if sek_amount is None:
    raise TransactionMissingSekValueError(transaction["id"], tx_currency, _iso_date(transaction["date"]))  # type: ignore[arg-type]
  abs_amount = abs(to_double(sek_amount))
  # Money out. The name is historical: the sign decides only which side the bank line sits on (credit for money out),
  # and the mapping's other account takes the opposite side. So the money-out branches below also book a refund to a
  # customer, and the money-in branches a refund from a supplier.
  is_expense = amount < 0
  is_foreign = tx_currency != "SEK"
  rate = transaction.get("exchange_rate")
  currency_meta = currency.build_currency_metadata(tx_currency, _d(abs(amount)) if is_foreign else None, None if rate is None else _d(rate))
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
    # Money out: a business expense, or a refund to a customer (legacy single debit/credit path).
    bank = credit_account or "1930"
    if vat_lines:
      # Has VAT handling (reverse charge, input VAT, or output VAT taken back).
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
    # Money in: income, or a refund from a supplier (legacy single debit/credit path).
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

  # The lines must balance before anyone previews or posts them, by the engine's own check (on the amounts as stored),
  # so only what the engine would refuse later is refused here. A single pair balances by construction; a learned line
  # pattern does not have to, since its lines keep their learned sides beside the full bank amount. An all-zero entry
  # has no difference and is left to the engine, which refuses it by its own rule.
  balance = line_balance(lines)
  if balance.difference != 0:
    raise TransactionLinesNotBalancedError(
      transaction["id"],
      balance.total_debit,
      balance.total_credit,
      mapping_result.get("all_lines_complete") is True and not mapping_result.get("default_private"),
    )
  return lines


class TransactionBusinessEventContext(TypedDict, total=False):
  """What a door knows about a bank-line booking decision beyond the mapping result, for the business event the posting
  port records (nothing is read from it while the port is off)."""

  # The category the row is stored with (a template's fallback, the category, or 'private').
  category: TransactionCategory | None
  # Where the kontering came from (a MAPPING_SOURCES key); derived from the mapping result when absent.
  source: str
  # The VAT treatment the booking was made under, when the door knows it.
  vatTreatment: str | None
  # The link basis the door stamps on the row: who decided, the rule, the operation.
  linkBasis: Mapping[str, Any] | None
  inboxItemId: str | None
  proposalId: str | None
  templateId: str | None
  counterpartyTemplateId: str | None


class TransactionEntryOptions(TypedDict, total=False):
  # The rules a recorded decision was made under (suggestion_log.rule_version), stamped on the verifikat at commit.
  rubricVersion: str | None
  # The door's side of the business event (posting port).
  businessEvent: TransactionBusinessEventContext


def transaction_business_event(
  transaction: Mapping[str, Any],
  mapping_result: Mapping[str, Any],
  context: TransactionBusinessEventContext | None = None,
  rubric_version: str | None = None,
) -> dict[str, Any]:
  """transactionBusinessEvent: the business event of a bank-line booking (kind bank.categorized). Pure: reads only the
  row, the mapping result and what the door passed."""
  ctx: TransactionBusinessEventContext = context or {}
  tx_currency = transaction.get("currency")
  sek_amount = resolve_sek_amount_or_null(transaction["amount"], transaction.get("amount_sek"), tx_currency, transaction.get("exchange_rate"))
  direction = "out" if to_double(transaction["amount"]) < 0 else "in"
  rule_id = (mapping_result.get("rule") or {}).get("id")
  template_id = mapping_result.get("template_id")
  source = ctx.get("source") or ("mappingRule" if rule_id else "bookingTemplate" if template_id else "mappingEngine")
  # The moms beside the business line, on the single-pair path only: there every vat_line is a moms line. A pattern's
  # vat_lines carry its business and tax lines too, and a private booking has none.
  vat_lines: list[Mapping[str, Any]] = list(mapping_result.get("vat_lines") or [])
  single_pair = not mapping_result.get("default_private") and not mapping_result.get("all_lines_complete")
  vat = _vat_beside_business_line(vat_lines, "debit" if direction == "out" else "credit") if single_pair and vat_lines else None
  link_basis = ctx.get("linkBasis") or {}
  link_evidence = link_basis.get("link_evidence")
  context_template_id = ctx.get("templateId")
  evidence = {
    "direction": direction,
    "document_id": transaction.get("document_id"),
    "inbox_item_id": ctx.get("inboxItemId"),
    "proposal_id": ctx.get("proposalId"),
    "template_id": context_template_id if context_template_id is not None else template_id,
    "counterparty_template_id": ctx.get("counterpartyTemplateId"),
    "rule_id": rule_id,
    "link_basis": link_basis.get("link_basis"),
    "link_evidence": link_evidence,
  }
  return {
    "kind": "bank.categorized",
    "category": category_for_transaction_category(ctx.get("category")),
    "occurredOn": _iso_date(transaction["date"]),
    "subject": {"type": "transaction", "id": transaction["id"]},
    "currency": tx_currency if tx_currency is not None else "SEK",
    "amount": _d(abs(to_double(transaction["amount"]))),
    "amountSek": None if sek_amount is None else _d(abs(to_double(sek_amount))),
    "taxAmounts": [{"tax": "vat", "treatment": ctx.get("vatTreatment"), "amount_sek": _d(vat)}] if vat is not None and vat >= 0 else [],
    "evidence": {key: value for key, value in evidence.items() if value is not None},
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version(source, rubric_version),
    "jurisdiction": "SE",
  }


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
  options: TransactionEntryOptions | None = None,
) -> dict[str, Any] | None:
  """createTransactionJournalEntry: the verifikat of a bank transaction from a mapping-engine result
  (source_type bank_transaction), lines from build_transaction_entry_lines.

  `notes` is audit text appended to the verifikationstext (representation deltagare and syfte). A date before the
  company's first räkenskapsår (the aktiekapital deposit paid in before registration) books on that year's first day,
  when it is open and unlocked, with the real date in the text (BFL 5 kap 7 §); any other date without an open period
  gives None. The transaction's cash account may carry its own verifikationsserie. `options.rubricVersion` is stamped on
  the verifikat; `options.businessEvent` is what the door knows about the posting, for its business event.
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
  rubric_version = (options or {}).get("rubricVersion")
  return await posting_port.post_journal_entry(
    session,
    company_id,
    user_id,
    event=lambda: transaction_business_event(transaction, mapping_result, (options or {}).get("businessEvent"), rubric_version),
    input_=input_,
    rubric_version=rubric_version,
  )
