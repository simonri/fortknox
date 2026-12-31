"""The till's card and Swish money as bank-row proposals (port of src/lib/pos-sales/payout-proposals.ts): for an open incoming row
in a company with an active POS connection, the proposal to book it against the connection's tender account (1686 by default) when
pos_payout_match finds it is that money. Plugged into the bank rows' proposals through api.common.composition.clearing_proposals;
reads pos_connections and pos_sales_days only, and the bank rows through the bank side's ClearingBankRows.
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.bank_leg import is_cash_ledger
from api.bookkeeping.booking_templates import strip_bank_noise
from api.bookkeeping.proposal import ClearingEvidence, account_proposal, clearing_reason_sv
from api.common.dates import add_days_iso, days_between_iso, today_iso_stockholm
from api.common.zod import js_trim
from api.integrations.js_date import js_date_ms
from api.transactions.clearing_proposals import ClearingBankRow, ClearingBankRows, ClearingProposer
from api.webshop_orders.pos_evaluate import json_number
from api.webshop_orders.pos_payout_match import (
  CARD_MAX_RUN_SPAN_DAYS,
  SWISH_MAX_LAG_DAYS,
  PayoutBankRow,
  PayoutCardDay,
  PayoutMatch,
  PayoutSwishReceipt,
  SwishMatch,
  match_pos_payouts,
)
from api.webshop_orders.pos_settings import resolve_pos_sales_settings
from api.webshop_orders.pos_types import PosTender, to_number

LOOKBACK_DAYS = 21
"""Days of bank rows and POS days read before the earliest asked row: enough for a week of tails to be paid off."""
SEGMENT_SPAN_DAYS = 31
"""Asked rows further apart than this are matched in separate windows."""

_CONFIDENCE = {"swish": 0.9, "swish_unmarked": 0.75, "days": 0.7, "balance": 0.6}
"""An exact Swish receipt on a row the bank calls Swish, one on another rail, a card fit by days, by balance."""

_SWISH_RAILS = frozenset({"swish", "transfer", "deposit", None})
"""Rails a Swish payment arrives on: the bank's Swish rail, a plain incoming transfer or deposit, or unclassified."""
_NOT_PAYOUT_RAILS = frozenset({"swish", "salary", "interest", "fee", "withdrawal", "autogiro", "e_invoice"})
"""Rails a card payout never arrives on."""
_RAIL_WORDS = frozenset(
  ("inbetalning betalning insättning överföring kredit referens ref från till via inb bet payment transfer deposit credit swish kort").split()
)
"""Banking words that name no counterparty, beyond the bank-noise phrases (strip_bank_noise): an incoming row's own wording."""

_SWISH_WORD = re.compile(r"\bswish\b", re.ASCII | re.IGNORECASE)
_OFFSET = re.compile(r"(?:[zZ]|[+-][0-9]{2}:?[0-9]{2})\Z")
_LEADING_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

_NAMES = {
  "swish": ("Swish från kassan", "Swish from the till"),
  "card": ("Kortutbetalning från kassan", "Card payout from the till"),
}


def names_counterparty(row: Mapping[str, Any]) -> bool:
  """Whether the row (text, merchant_name) names who paid: a merchant, or a word of three letters or more that is not banking
  wording."""
  if js_trim(row["merchant_name"] or ""):
    return True
  noiseless = strip_bank_noise(row["text"].lower())
  words = "".join(ch if unicodedata.category(ch)[0] in "LN" else " " for ch in noiseless).split()
  return any(len(w) >= 3 and w not in _RAIL_WORDS and all(unicodedata.category(ch)[0] == "L" for ch in w) for w in words)


def says_swish(row: Mapping[str, Any]) -> bool:
  """The row (text, transaction_method) says Swish itself: the bank's rail, or the word."""
  return row["transaction_method"] == "swish" or _SWISH_WORD.search(row["text"]) is not None


def _instant_day(paid_at: str) -> str | None:
  """The Swedish calendar date of an instant, or None when it reads as none (or one no calendar date holds)."""
  ms = js_date_ms(paid_at)
  if ms is None:
    return None
  try:
    return today_iso_stockholm(datetime.fromtimestamp(ms / 1000, UTC))
  except (OverflowError, OSError, ValueError):
    return None


def receipt_paid_on(paid_at: str | None, business_date: str) -> str:
  """The Swedish calendar date a receipt was paid: from paidAt when it carries an offset, its own date when it is local time, the
  business date when it is missing or lies more than a day off it (a restaurant's day runs past midnight, so the day after is
  normal)."""
  if not paid_at:
    return business_date
  day: str | None = None
  if _OFFSET.search(js_trim(paid_at)):
    day = _instant_day(paid_at)
  elif leading := _LEADING_DATE.match(paid_at):
    day = leading.group()
  return day if day and 0 <= days_between_iso(business_date, day) <= 1 else business_date


@dataclass(frozen=True, slots=True)
class _ConnectionAccounts:
  """The tender account per kind, or None when the kind is unmapped or books straight to a cash ledger."""

  id: str
  card: str | None
  swish: str | None


@dataclass(frozen=True, slots=True)
class _DaySummary:
  id: str
  connection_id: str
  business_date: str
  currency: str
  tenders: Sequence[PosTender]


def _clearing_account(account: str | None) -> str | None:
  """A tender account a bank row can clear: mapped, and not a cash ledger (the row's own side)."""
  return account if account and not is_cash_ledger(account) else None


def _tender_sum(tenders: Sequence[PosTender], kind: Literal["card", "swish"]) -> Decimal:
  return sum((to_number(t.get("amount")) for t in tenders if t.get("kind") == kind), Decimal(0))


def _segments(asked: Sequence[ClearingBankRow]) -> list[list[ClearingBankRow]]:
  """The asked rows in windows of at most SEGMENT_SPAN_DAYS."""
  out: list[list[ClearingBankRow]] = []
  for row in sorted(asked, key=lambda r: r["date"]):
    if out and days_between_iso(out[-1][0]["date"], row["date"]) <= SEGMENT_SPAN_DAYS:
      out[-1].append(row)
    else:
      out.append([row])
  return out


async def _load_connections(session: AsyncSession, company_id: Any) -> list[_ConnectionAccounts]:
  rows = await session.execute(
    text("SELECT id, settings FROM pos_connections WHERE company_id = CAST(:c AS uuid) AND status = 'active'"), {"c": str(company_id)}
  )
  out: list[_ConnectionAccounts] = []
  for row in rows.mappings():
    accounts = resolve_pos_sales_settings(row["settings"])["tender_accounts"]
    connection = _ConnectionAccounts(str(row["id"]), _clearing_account(accounts["card"]), _clearing_account(accounts["swish"]))
    if connection.card or connection.swish:
      out.append(connection)
  return out


async def _load_days(session: AsyncSession, company_id: Any, connection_ids: list[str], from_: str, to: str) -> list[_DaySummary]:
  rows = await session.execute(
    text(
      """SELECT id, connection_id, business_date, currency, tenders FROM pos_sales_days
          WHERE company_id = CAST(:c AS uuid) AND connection_id = ANY(CAST(:connections AS uuid[])) AND status <> 'empty'
            AND business_date >= CAST(CAST(:from AS text) AS date) AND business_date <= CAST(CAST(:to AS text) AS date)
          ORDER BY id"""
    ),
    {"c": str(company_id), "connections": connection_ids, "from": from_, "to": to},
  )
  return [
    _DaySummary(
      id=str(r["id"]),
      connection_id=str(r["connection_id"]),
      business_date=r["business_date"].isoformat(),
      currency=(r["currency"] or "").upper(),
      tenders=r["tenders"] if isinstance(r["tenders"], list) else [],
    )
    for r in rows.mappings()
  ]


async def _load_swish_receipts(session: AsyncSession, company_id: Any, days: Sequence[_DaySummary]) -> list[PayoutSwishReceipt]:
  """The Swish receipts of these days: a sale paid with one of the day's Swish methods, gross + tips. Only the receipts are read,
  never the whole model: categories and the archived answer stay in the table."""
  by_id = {d.id: d for d in days}
  rows = await session.execute(
    text("SELECT id, day->'receipts' AS receipts FROM pos_sales_days WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[])) ORDER BY id"),
    {"c": str(company_id), "ids": list(by_id)},
  )
  out: list[PayoutSwishReceipt] = []
  for row in rows.mappings():
    if not isinstance(row["receipts"], list):
      continue
    day = by_id[str(row["id"])]
    methods = {js_trim(t["method"]).lower() for t in day.tenders if t["kind"] == "swish"}
    for receipt in row["receipts"]:
      if not isinstance(receipt, dict) or receipt.get("kind") != "sale" or not isinstance(receipt.get("method"), str):
        continue
      amount = to_number(receipt.get("gross")) + to_number(receipt.get("tips"))
      if js_trim(receipt["method"]).lower() not in methods or amount <= 0:
        continue
      number = receipt.get("number")
      out.append(
        PayoutSwishReceipt(
          day_id=day.id,
          connection_id=day.connection_id,
          business_date=day.business_date,
          number="" if number is None else str(number),
          paid_on=receipt_paid_on(receipt.get("paidAt"), day.business_date),
          amount=amount,
        )
      )
  return out


def _payout_row(row: ClearingBankRow, booked: bool, currencies: frozenset[str]) -> PayoutBankRow:
  same_currency = (row["currency"] or "").upper() in currencies
  method = row["transaction_method"]
  return PayoutBankRow(
    id=row["id"],
    date=row["date"],
    amount=to_number(row["amount"]),
    booked=booked,
    swish=same_currency and (booked or method in _SWISH_RAILS),
    card=same_currency and (booked or not (says_swish(row) or method in _NOT_PAYOUT_RAILS or names_counterparty(row))),
  )


def payout_proposal(match: PayoutMatch, account: str, row: Mapping[str, Any]) -> dict[str, Any]:
  """The proposal for one matched row."""
  if isinstance(match, SwishMatch):
    kind = "swish"
    confidence = _CONFIDENCE["swish" if says_swish(row) else "swish_unmarked"]
    evidence: ClearingEvidence = {
      "channel": "pos",
      "kind": "swish",
      "fit": "receipt",
      "account": account,
      "business_dates": [match.business_date],
      "receipt_number": match.receipt_number,
      "expected_amount": json_number(match.expected),
    }
  else:
    kind = "card"
    confidence = _CONFIDENCE[match.fit]
    evidence = {
      "channel": "pos",
      "kind": "card",
      "fit": match.fit,
      "account": account,
      "business_dates": match.business_dates,
      "expected_amount": json_number(match.expected),
    }
  name_sv, name_en = _NAMES[kind]
  base = account_proposal(
    {
      "id": f"clearing:pos:{kind}",
      "source": "clearing",
      "account": account,
      "label": name_sv,
      # An income row against a balance-sheet account: no moms, no revenue account.
      "category": "income_other",
      "vat_treatment": "exempt",
      "amount": row["amount"],
      "confidence": confidence,
      "description": clearing_reason_sv(evidence),
    }
  )
  return {**base, "name_en": name_en, "requires_review": True, "clearing": evidence}


async def _propose_segment(
  session: AsyncSession, company_id: Any, asked: Sequence[ClearingBankRow], bank: ClearingBankRows, connections: Sequence[_ConnectionAccounts]
) -> dict[str, dict[str, Any]]:
  first, last = asked[0]["date"], asked[-1]["date"]
  rows_from = add_days_iso(first, -LOOKBACK_DAYS)
  # Rows a few days after the last asked one may already be booked against the account, and claim what they cleared first.
  rows_to = add_days_iso(last, SWISH_MAX_LAG_DAYS)
  days = await _load_days(session, company_id, [c.id for c in connections], add_days_iso(rows_from, -CARD_MAX_RUN_SPAN_DAYS), rows_to)
  if not days:
    return {}

  by_connection = {c.id: c for c in connections}
  card_days = [
    PayoutCardDay(d.id, d.connection_id, d.business_date, card)
    for d in days
    if by_connection[d.connection_id].card and (card := _tender_sum(d.tenders, "card")) > 0
  ]
  # Receipts an asked row could claim, the ones the rows competing with it could (two lag windows back), and the ones the booked
  # rows after it hold, so a booked row never takes an asked row's receipt for want of its own.
  receipts_from = add_days_iso(first, -(3 * SWISH_MAX_LAG_DAYS + 2))
  swish_days = [d for d in days if by_connection[d.connection_id].swish and receipts_from <= d.business_date <= rows_to and _tender_sum(d.tenders, "swish") > 0]
  receipts = await _load_swish_receipts(session, company_id, swish_days) if swish_days else []
  if not card_days and not receipts:
    return {}

  accounts = list(dict.fromkeys(a for c in connections for a in (c.card, c.swish) if a))
  open_by_id = {r["id"]: r for r in [*await bank.open(rows_from, rows_to), *asked]}
  cleared = await bank.cleared(accounts, rows_from, rows_to)
  currencies = frozenset(d.currency for d in days if d.currency)
  rows = [
    *(_payout_row(r, False, currencies) for r in open_by_id.values()),
    *(_payout_row(r, True, currencies) for r in cleared if r["id"] not in open_by_id),
  ]

  matches = match_pos_payouts(card_days=card_days, receipts=receipts, rows=rows)
  out: dict[str, dict[str, Any]] = {}
  for row in asked:
    match = matches.get(row["id"])
    if match is None:
      continue
    connection = by_connection[match.connection_id]
    account = connection.swish if isinstance(match, SwishMatch) else connection.card
    if account:
      out[row["id"]] = payout_proposal(match, account, row)
  return out


async def propose_pos_payouts(session: AsyncSession, company_id: Any, asked: Sequence[ClearingBankRow], bank: ClearingBankRows) -> dict[str, dict[str, Any]]:
  if not asked:
    return {}
  # The one read a company without a till pays.
  connections = await _load_connections(session, company_id)
  if not connections:
    return {}
  out: dict[str, dict[str, Any]] = {}
  for segment in _segments(asked):
    out |= await _propose_segment(session, company_id, segment, bank, connections)
  return out


POS_PAYOUT_PROPOSER = ClearingProposer(id="pos-payouts", module="pos", propose=propose_pos_payouts)
