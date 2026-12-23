"""How the company last booked a bank row of the same counterparty, "as last time" (port of
src/lib/transactions/booking-precedent.ts), read from the posted verifikat, as a proposal for a row no counterparty rule
proposes for (api.transactions.propose, for a company in BOOKING_PRECEDENT_COMPANY_IDS).

Which earlier rows count is booking_precedents' answer (the python_service port of the RPC of migration 20261123193100):
the same counterparty key, booked by a posted verifikat that is not a storno, dated within the window. What such a booking
says is read here, by the definitions the rest of the bank side reads a verifikat by:

  - the account is business_account_of_lines, the rule the decision log reads a final booking by. A booking with none or
    several is passed over for the next most recent one;
  - the moms is none when the verifikat carries no moms line, otherwise what verifikat_template_shape reads off it: a rate,
    or reverse charge. A booking whose moms that reading cannot state as one treatment on the same account is passed over.

A verifikat that clears a receivable or a payable settles an invoice: it says how a debt was paid, not how the counterparty
is booked, and is passed over too (clears_an_invoice). Only earlier rows where the money moved the same way as on the row
count. The proposal is one account against the bank with that moms. It is no rule: source 'precedent' never books without a
review (direct_booking), however many earlier bookings agree.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.client_account_names import get_account_name
from api.agent.suggestion_log.business_account import business_account_of_lines, carries_moms_line
from api.bookkeeping.bank_leg import BANK_LEG_PLACEHOLDER, is_cash_ledger
from api.bookkeeping.counterparty_templates import calculate_confidence, names_counterparty, normalize_counterparty_name
from api.bookkeeping.invoice_clearing import clears_an_invoice
from api.bookkeeping.proposal import account_proposal, category_for_account
from api.bookkeeping.skatteverket_payment import is_skatteverket_payment
from api.bookkeeping.vat_entries import BankRowNature, vat_account_nature
from api.bookkeeping.verifikat_template_shape import verifikat_template_shape
from api.common.dates import add_days_iso, today_iso_stockholm
from api.money import round_ore_double, to_double

PRECEDENT_WINDOW_DAYS = 365
"""How far back an earlier booking counts, in days of the bank row's date."""

PRECEDENT_BOOKINGS_READ = 20
"""The earlier bookings read per counterparty, newest first: the count a proposal carries (seen_count) never exceeds it."""

type PrecedentBooking = dict[str, Any]
"""One earlier booked bank row, as booking_precedents answers it: {transaction_id, date, amount, journal_entry_id,
settlement_ledger, lines: [{account, debit, credit}]}."""

# The payment-method phrases of grant_names_counterparty (python_service), which names no one by itself.
_METHOD_PHRASES = (
  "överföring via internet",
  "överföring via mobil",
  "överföring via app",
  "överföring inom bank",
  "överföring mellan konton",
  "internetbetalning",
  "internet bet",
  "mobilbetalning",
  "direktbetalning",
  "direktöverföring",
  "autogirobetalning",
  "autogiro",
  "bg-betalning",
  "bg betalning",
  "pg-betalning",
  "pg betalning",
  "bgmax",
  "bg-inb",
  "plusgiro",
  "bankgiro",
  "swish till",
  "swish från",
  "swish-betalning",
  "kortköp",
  "kortbetalning",
  "webbköp",
  "överföring",
  "insättning",
)


def _grant_names_counterparty(expression: str) -> str:
  """grant_names_counterparty(expression) as SQL: a letter is left once the payment-method phrases are gone."""
  sql = f"lower(coalesce({expression}, ''))"
  for phrase in _METHOD_PHRASES:
    sql = f"replace({sql}, '{phrase}', ' ')"
  return f"{sql} ~ '[[:alpha:]]'"


_ROW_TEXT = "coalesce(nullif(t.merchant_name, ''), nullif(t.original_description, ''), t.description)"

# The RPC's own statement. RLS on transactions and journal_entries is the caller_is_company_member line (PLAN 4.2); the
# key expression and "journal_entry_id IS NOT NULL" are those of idx_transactions_booked_counterparty_key, word for word.
_BOOKING_PRECEDENTS_SQL = f"""
  WITH named AS MATERIALIZED (
    SELECT d.raw_name, public.normalize_counterparty_key(d.raw_name) AS counterparty_key
    FROM (SELECT DISTINCT u.raw_name FROM unnest(CAST(:names AS text[])) AS u(raw_name) WHERE u.raw_name IS NOT NULL AND u.raw_name <> '') d
    WHERE {_grant_names_counterparty("d.raw_name")}
  ),
  keys AS MATERIALIZED (
    SELECT DISTINCT counterparty_key FROM named WHERE char_length(counterparty_key) >= 2
  ),
  booked AS MATERIALIZED (
    SELECT k.counterparty_key, b.transaction_id, b.date, b.amount, b.journal_entry_id, b.cash_account_id
    FROM keys k
    CROSS JOIN LATERAL (
      SELECT t.id AS transaction_id, t.date, t.amount, t.journal_entry_id, t.cash_account_id
      FROM public.transactions t
      JOIN public.journal_entries je ON je.id = t.journal_entry_id
      WHERE t.company_id = CAST(:c AS uuid)
        AND public.normalize_counterparty_key({_ROW_TEXT}) = k.counterparty_key
        AND t.journal_entry_id IS NOT NULL
        AND t.date >= CAST(:from_date AS date)
        AND {_grant_names_counterparty(_ROW_TEXT)}
        AND je.company_id = CAST(:c AS uuid)
        AND je.status = 'posted'
        AND je.source_type <> 'storno'
        AND (SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:c AS uuid)))
      ORDER BY t.date DESC, t.id DESC
      LIMIT greatest(1, least(coalesce(CAST(:per_counterparty AS integer), 20), 50))
    ) b
  )
  SELECT CAST(jsonb_build_object(
    'names',
    (SELECT coalesce(jsonb_object_agg(n.raw_name, n.counterparty_key), '{{}}'::jsonb) FROM named n WHERE char_length(n.counterparty_key) >= 2),
    'bookings',
    (
      SELECT coalesce(jsonb_object_agg(g.counterparty_key, g.bookings), '{{}}'::jsonb)
      FROM (
        SELECT b.counterparty_key,
          jsonb_agg(
            jsonb_build_object(
              'transaction_id', b.transaction_id,
              'date', b.date,
              'amount', b.amount,
              'journal_entry_id', b.journal_entry_id,
              'settlement_ledger',
              (SELECT ca.ledger_account FROM public.cash_accounts ca WHERE ca.id = b.cash_account_id AND ca.company_id = CAST(:c AS uuid)),
              'lines',
              (
                SELECT coalesce(
                  jsonb_agg(jsonb_build_object('account', l.account_number, 'debit', l.debit_amount, 'credit', l.credit_amount) ORDER BY l.sort_order, l.id),
                  '[]'::jsonb
                )
                FROM public.journal_entry_lines l
                WHERE l.journal_entry_id = b.journal_entry_id
              )
            )
            ORDER BY b.date DESC, b.transaction_id DESC
          ) AS bookings
        FROM booked b
        GROUP BY b.counterparty_key
      ) g
    )
  ) AS text)
"""


async def booking_precedents(
  session: AsyncSession, company_id: UUID | str, names: Sequence[str], from_date: date, per_counterparty: int | None = PRECEDENT_BOOKINGS_READ
) -> dict[str, Any]:
  """The RPC's jsonb answer `{names: {text: key}, bookings: {key: [PrecedentBooking]}}`: the company's bank rows of each
  counterparty key, booked by a posted verifikat that is not a storno, dated from `from_date`, newest first, at most
  `per_counterparty` (1..50). In a savepoint: a failed read raises and leaves the caller's transaction usable."""
  async with session.begin_nested():
    answer = await session.scalar(
      text(_BOOKING_PRECEDENTS_SQL), {"c": str(company_id), "names": list(names), "from_date": from_date, "per_counterparty": per_counterparty}
    )
  return dict(json.loads(answer or "{}"))


def precedent_text(tx: Mapping[str, Any]) -> str | None:
  """precedentText: the text a row's counterparty is read from, as the counterparty templates read it: the merchant name,
  else the bank's original description, else the description. None when the row has no precedent to look for: a text that
  names no one, a key shorter than two characters, or a payment to Skatteverket, which books on the skattekonto by rule."""
  raw = tx.get("merchant_name") or tx.get("original_description") or tx.get("description")
  if not raw or not names_counterparty(raw):
    return None
  if len(normalize_counterparty_name(raw)) < 2:
    return None
  if is_skatteverket_payment(tx):
    return None
  return str(raw)


async def load_booking_precedents(
  session: AsyncSession, company_id: UUID | str, transactions: Sequence[Mapping[str, Any]], today: str | None = None
) -> dict[str, list[PrecedentBooking]]:
  """loadBookingPrecedents: the earlier bookings of each row's counterparty by row id, newest first, never the row itself:
  one database call for all the rows. A row without a text to look for, or whose counterparty was never booked in the
  window, has no entry."""
  texts = {str(tx["id"]): raw for tx in transactions if (raw := precedent_text(tx))}
  if not texts:
    return {}

  from_date = date.fromisoformat(add_days_iso(today or today_iso_stockholm(), -PRECEDENT_WINDOW_DAYS))
  answer = await booking_precedents(session, company_id, list(dict.fromkeys(texts.values())), from_date, PRECEDENT_BOOKINGS_READ)

  names, bookings = answer.get("names") or {}, answer.get("bookings") or {}
  out: dict[str, list[PrecedentBooking]] = {}
  for tx_id, raw in texts.items():
    earlier = [b for b in bookings.get(names.get(raw)) or [] if str(b["transaction_id"]) != tx_id]
    if earlier:
      out[tx_id] = earlier
  return out


@dataclass(frozen=True, slots=True)
class BookedAs:
  """What one earlier booking booked: the account, its moms, and what kind of booking the moms says it was (a purchase's or
  a sale's; None when the booking carried none)."""

  account: str
  vat_treatment: str
  nature: BankRowNature | None


_READABLE_TREATMENTS = frozenset({"standard_25", "reduced_12", "reduced_6", "reverse_charge"})


def booked_as(booking: Mapping[str, Any]) -> BookedAs | None:
  """bookedAs: the account and moms of one earlier booking, or None when its lines do not say one of each."""
  lines = booking["lines"]
  if clears_an_invoice([line["account"] for line in lines]):
    return None
  ledgers = [booking["settlement_ledger"]] if booking.get("settlement_ledger") else []
  account = business_account_of_lines(lines, ledgers)
  if not account:
    return None
  if not carries_moms_line(lines):
    return BookedAs(account, "exempt", None)

  # A row on a card or another non-19xx ledger of its own is read with the bank placeholder on its bank leg, as the
  # bank-link learner reads it.
  shape = verifikat_template_shape(
    [
      {
        "account": BANK_LEG_PLACEHOLDER if line["account"] in ledgers and not is_cash_ledger(line["account"]) else line["account"],
        "amount": round_ore_double(to_double(line["debit"] or 0) - to_double(line["credit"] or 0)),
      }
      for line in lines
    ]
  )
  if shape is None or shape["line_pattern"]:
    return None
  if account not in (shape["debit_account"], shape["credit_account"]):
    return None
  if shape["vat_treatment"] not in _READABLE_TREATMENTS:
    return None
  return BookedAs(account, shape["vat_treatment"], vat_account_nature(shape["vat_account"]))


def precedent_proposal(tx: Mapping[str, Any], bookings: Sequence[PrecedentBooking], entity_type: str | None = None) -> dict[str, Any] | None:
  """precedentProposal: the proposal for a row from the earlier bookings of its counterparty (newest first), or None when
  none of them says how to book it. The newest readable booking where the money moved the same way decides; seen_count is
  how many of the readable ones booked the same account with the same moms, itself included."""
  amount = tx["amount"]
  same_way = [
    b for b in bookings if str(b["transaction_id"]) != str(tx["id"]) and amount != 0 and to_double(b["amount"]) != 0 and (b["amount"] > 0) == (amount > 0)
  ]
  read = [booked for b in same_way if (booked := booked_as(b)) is not None]
  # Reverse charge is a purchase's: on money in the engine books no set, so the row would not be booked as it was.
  last = next((b for b in read if not (b.vat_treatment == "reverse_charge" and amount > 0)), None)
  if last is None:
    return None

  agree = sum(1 for b in read if b.account == last.account and b.vat_treatment == last.vat_treatment)
  return {
    **account_proposal(
      {
        "id": f"precedent:{last.account}",
        "source": "precedent",
        "account": last.account,
        "label": get_account_name(last.account),
        "category": _precedent_category(last, amount, entity_type),
        "vat_treatment": last.vat_treatment,
        "amount": amount,
        "confidence": to_double(calculate_confidence(agree)),
        "description": f"Som förra gången: bokförd så {agree} {'gång' if agree == 1 else 'gånger'} tidigare",
      }
    ),
    "requires_review": True,
    "seen_count": agree,
  }


def _precedent_category(last: BookedAs, amount: Any, entity_type: str | None) -> str:
  """The category the booking is made under: it decides which side the account and its moms take. The moms says whether the
  earlier booking was a purchase or a sale; without moms the row's own direction does. The account's own category is kept
  when it is of that kind."""
  nature = last.nature or ("expense" if amount < 0 else "income")
  own = category_for_account(last.account, entity_type)
  if own.startswith(f"{nature}_"):
    return own
  return "expense_other" if nature == "expense" else "income_other"
