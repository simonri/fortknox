"""The two duplicate shapes of a typed verifikat, read against the books as they are before it is posted (port of
src/lib/bookkeeping/voucher-duplicate-check.ts).

  - POSSIBLE_DUPLICATE_VOUCHER: a posted verifikat on the same date with the same text and the same amounts. The
    accounts are left out of the comparison on purpose: the duplicate Accounted's 2026-10-26 sweep confirmed was an
    agent re-posting a batch 90 minutes later with 2641 where the first run had 2640, instead of correcting it.
  - BANK_MOVEMENT_ALREADY_BOOKED: a line on a bank account whose money a bank row of that account already books, within
    the window the bank side's own guard uses. The bank booking guard (api.transactions.booking_duplicate) covers the
    order "voucher first, bank row later"; this covers the other order.

Both are warnings, never refusals: four fishing permits sold on one day are four identical vouchers, and two equal
payments in a week are real.
"""

import math
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_series_resolver import format_voucher
from api.common.dates import add_days_iso
from api.common.format import format_amount
from api.common.zod import compile_js_regex, js_trim
from api.money import js_math_round, round_ore, to_double
from api.transactions.booking_duplicate import is_bank_range_account

# ± days a booked bank row may lie from the voucher date and still be the same money (the bank guard's voucher window).
BANK_ROW_WINDOW_DAYS = 7
# Posted verifikat on one date read for the same-voucher comparison.
SAME_DAY_LIMIT = 500
# Rows of one amount on one account inside the window, booked or not.
BANK_ROW_LIMIT = 20

_WHITESPACE = compile_js_regex(r"\s+")


def _normalized_text(value: str) -> str:
  return _WHITESPACE.sub(" ", js_trim(value)).lower()


def _number(value: Any) -> float:
  """`Number(value) || 0`: an amount left out or unreadable is no amount."""
  if value is None or value == "":
    return 0.0
  try:
    number = to_double(value)
  except (ArithmeticError, ValueError):
    return 0.0
  return 0.0 if math.isnan(number) else number


def _amount_key(lines: Iterable[Mapping[str, Any]]) -> list[str]:
  """The verifikat's amounts as a sorted multiset in öre, accounts left out."""

  def side(line: Mapping[str, Any]) -> str:
    debit = int(js_math_round(_number(line.get("debit_amount")) * 100))
    return f"D{debit}" if debit > 0 else f"C{int(js_math_round(_number(line.get('credit_amount')) * 100))}"

  return sorted(side(line) for line in lines)


async def _find_same_voucher(
  session: AsyncSession,
  company_id: UUID | str,
  input: Mapping[str, Any],  # noqa: A002 (the TS name)
  exclude_journal_entry_id: str | None,
) -> dict[str, Any] | None:
  wanted = _normalized_text(input["description"])
  if not wanted:
    return None
  rows = (
    await session.execute(
      text("""
        SELECT je.id::text AS id, je.voucher_series, je.voucher_number, je.description,
               (SELECT json_agg(json_build_object('debit_amount', l.debit_amount, 'credit_amount', l.credit_amount))
                  FROM journal_entry_lines l WHERE l.journal_entry_id = je.id) AS lines
          FROM journal_entries je
         WHERE je.company_id = CAST(:company AS uuid) AND je.entry_date = CAST(CAST(:entry_date AS text) AS date) AND je.status = 'posted'
         ORDER BY je.created_at ASC
         LIMIT :limit
      """),
      {"company": str(company_id), "entry_date": input["entry_date"], "limit": SAME_DAY_LIMIT},
    )
  ).mappings()

  key = _amount_key(input["lines"])
  twin = next(
    (
      row
      for row in rows
      if row["id"] != exclude_journal_entry_id and _normalized_text(row["description"] or "") == wanted and _amount_key(row["lines"] or []) == key
    ),
    None,
  )
  if twin is None:
    return None
  voucher = format_voucher(twin)
  return {
    "code": "POSSIBLE_DUPLICATE_VOUCHER",
    "message_sv": (
      f"Verifikation {voucher} har samma datum, text och belopp. Bokför inte samma affärshändelse två gånger: "
      + "är den befintliga fel, rätta den i stället för att bokföra en ny."
    ),
    "message_en": (
      f"Voucher {voucher} has the same date, text and amounts. Do not book one business event twice: "
      + "if the existing voucher is wrong, correct it instead of posting a new one."
    ),
    "details": {"journal_entry_id": twin["id"], "voucher": voucher, "entry_date": input["entry_date"]},
  }


async def _find_booked_bank_row(
  session: AsyncSession,
  company_id: UUID | str,
  input: Mapping[str, Any],  # noqa: A002 (the TS name)
) -> dict[str, Any] | None:
  bank_lines = [line for line in input["lines"] if is_bank_range_account(line["account_number"])]
  if not bank_lines:
    return None

  company = str(company_id)
  cash_accounts = (
    (
      await session.execute(
        text("SELECT id::text AS id, ledger_account FROM cash_accounts WHERE company_id = CAST(:company AS uuid) AND ledger_account = ANY(:accounts)"),
        {"company": company, "accounts": list(dict.fromkeys(line["account_number"] for line in bank_lines))},
      )
    )
    .mappings()
    .all()
  )

  for line in bank_lines:
    signed = round_ore(_number(line.get("debit_amount")) - _number(line.get("credit_amount")))
    cash_ids = [c["id"] for c in cash_accounts if c["ledger_account"] == line["account_number"]]
    if signed == 0 or not cash_ids:
      continue

    candidates = (
      (
        await session.execute(
          text("""
            SELECT id::text AS id, date::text AS date
              FROM transactions
             WHERE company_id = CAST(:company AS uuid) AND cash_account_id = ANY(CAST(:cash_ids AS uuid[])) AND amount = :amount
               AND (currency IS NULL OR currency = 'SEK')
               AND date >= CAST(CAST(:from_date AS text) AS date) AND date <= CAST(CAST(:to_date AS text) AS date)
             LIMIT :limit
          """),
          {
            "company": company,
            "cash_ids": cash_ids,
            "amount": signed,
            "from_date": add_days_iso(input["entry_date"], -BANK_ROW_WINDOW_DAYS),
            "to_date": add_days_iso(input["entry_date"], BANK_ROW_WINDOW_DAYS),
            "limit": BANK_ROW_LIMIT,
          },
        )
      )
      .mappings()
      .all()
    )
    if not candidates:
      continue

    # The live verifikat that book these rows, however they are anchored.
    anchors = await session.execute(
      text("""
        SELECT transaction_id::text, journal_entry_id::text FROM bank_row_anchors
         WHERE company_id = CAST(:company AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))
      """),
      {"company": company, "ids": [c["id"] for c in candidates]},
    )
    anchor_of: dict[str, str] = {row[0]: row[1] for row in anchors}
    hit = next((c for c in candidates if c["id"] in anchor_of), None)
    if hit is None:
      continue
    journal_entry_id = anchor_of[hit["id"]]

    entry = (
      (
        await session.execute(
          text("SELECT voucher_series, voucher_number FROM journal_entries WHERE company_id = CAST(:company AS uuid) AND id = CAST(:id AS uuid)"),
          {"company": company, "id": journal_entry_id},
        )
      )
      .mappings()
      .one_or_none()
    )
    if entry is None:
      continue

    voucher = format_voucher(entry)
    account = line["account_number"]
    amount = f"{format_amount(abs(signed))} kr"
    return {
      "code": "BANK_MOVEMENT_ALREADY_BOOKED",
      "message_sv": (
        f"Bankraden {hit['date']} på {amount} på konto {account} är redan bokförd som {voucher}. Samma pengar bokförs bara en gång: "
        + f"hör underlaget till den raden, koppla det till {voucher} i stället."
      ),
      "message_en": (
        f"The bank row of {hit['date']} for {amount} on account {account} is already booked as {voucher}. The same money is booked once: "
        + f"if the underlag belongs to that row, attach it to {voucher} instead."
      ),
      "details": {
        "transaction_id": hit["id"],
        "transaction_date": hit["date"],
        "amount": signed,
        "account": account,
        "journal_entry_id": journal_entry_id,
        "voucher": voucher,
      },
    }
  return None


async def detect_voucher_duplicates(
  session: AsyncSession,
  company_id: UUID | str,
  input: Mapping[str, Any],  # noqa: A002 (the TS name)
  *,
  exclude_journal_entry_id: str | None = None,
) -> list[dict[str, Any]]:
  """detectVoucherDuplicates: the duplicate warnings for `input` (entry_date, description, lines). Raises when a read
  fails; the guard logs it and lets the booking continue."""
  same_voucher = await _find_same_voucher(session, company_id, input, exclude_journal_entry_id)
  bank_row = await _find_booked_bank_row(session, company_id, input)
  return [w for w in (same_voucher, bank_row) if w is not None]
