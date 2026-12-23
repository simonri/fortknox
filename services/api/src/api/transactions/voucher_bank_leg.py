"""How much of a verifikat's bank leg is still free for one more bank row (port of src/lib/transactions/voucher-bank-leg.ts,
body ported ahead by reconciliation.delta.04 for matchPairs' dry run and the bank link core; banking.api.19 owns it).

Several rows may share one verifikat (N:1: a salary run paid in several transfers), but only as far as the verifikat
books money on the bank account: two payments of 2 800 kr cannot both be the 2 800 kr one verifikat books (GitHub
#3507). Every other row whose pointer names the verifikat holds it at its whole amount, and every bank_line slice of
another row at its allocated amount; a row anchored both ways counts once, at its whole amount.

The room is counted per direction: a deposit takes what the verifikat debits on the account, a payout what it credits.
A verifikat that books nothing in the row's direction cannot take the row at all: the bank-anchor guard refuses that
write (assert_bank_anchor_journal) and books_direction asks its question first (crm#1583). The bulk link to an existing
verifikat applies the same rule on the sum of its rows (bulk_book_transactions): change one, change the other.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ledger_line_amount import ledger_line_amount_in
from api.common.js_json import js_number
from api.money import round_ore

BANK_LEG_ROOM_TOLERANCE = Decimal("0.011")
"""One öre, the widest slack a link is ever proposed under (the matcher's auto_fuzzy band), plus the TS's float headroom."""

_ZERO = Decimal("0.005")


@dataclass(frozen=True, slots=True)
class BankLegHolder:
  """A row that already holds part of a verifikat's bank leg."""

  transaction_id: str
  # Signed (+ money in, - money out), in `currency`: the whole row for a pointer, the slice for a bank_line row.
  amount: Decimal
  currency: str
  cash_account_id: str | None


async def read_bank_leg_holders(
  session: AsyncSession, company_id: Any, journal_entry_ids: Iterable[str], exclude_transaction_ids: Iterable[str] = ()
) -> dict[str, list[BankLegHolder]] | None:
  """readBankLegHolders: the rows holding each verifikat, other than `exclude_transaction_ids` (the rows being linked
  now), pointers first. None on a read error (the TS's `ok: false`): a caller that cannot see who holds a verifikat must
  not link to it."""
  ids = list(dict.fromkeys(str(i) for i in journal_entry_ids))
  excluded = {str(i) for i in exclude_transaction_ids}
  holders: dict[str, list[BankLegHolder]] = {}
  if not ids:
    return holders
  params = {"c": str(company_id), "ids": ids}
  try:
    async with session.begin_nested():
      slices = (
        await session.execute(
          text("""
            SELECT l.transaction_id, l.journal_entry_id, l.allocated_amount AS amount, t.currency, t.cash_account_id
              FROM transaction_voucher_links l JOIN transactions t ON t.id = l.transaction_id
             WHERE l.company_id = CAST(:c AS uuid) AND l.role = 'bank_line' AND l.journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          params,
        )
      ).all()
      pointers = (
        await session.execute(
          text("""
            SELECT id AS transaction_id, journal_entry_id, amount, currency, cash_account_id FROM transactions
             WHERE company_id = CAST(:c AS uuid) AND journal_entry_id = ANY(CAST(:ids AS uuid[]))
          """),
          params,
        )
      ).all()
  except DBAPIError:
    return None

  pointer_keys = {(str(r.transaction_id), str(r.journal_entry_id)) for r in pointers}
  for row in [*pointers, *(r for r in slices if (str(r.transaction_id), str(r.journal_entry_id)) not in pointer_keys)]:
    if str(row.transaction_id) in excluded or row.amount is None:
      continue
    holders.setdefault(str(row.journal_entry_id), []).append(
      BankLegHolder(str(row.transaction_id), round_ore(row.amount), row.currency or "SEK", None if row.cash_account_id is None else str(row.cash_account_id))
    )
  return holders


def holders_on_account(holders: Iterable[BankLegHolder], *, cash_account_id: str | None, currency: str) -> list[BankLegHolder]:
  """holdersOnAccount: the holders on the same bank account as the row being linked: the same currency and the same cash
  account. A holder with no cash account (legacy) counts against a bound row: counting it can only refuse a link. A row
  with no cash account counts only holders without one too."""
  return [h for h in holders if h.currency == currency and h.cash_account_id in (None, cash_account_id)]


@dataclass(slots=True)
class BankLegRoom:
  """What a verifikat books on one bank account and what its holders already take, per direction."""

  # What the verifikat debits on the account (money in), >= 0, in the row's currency; booked_out what it credits, <= 0.
  booked_in: Decimal
  booked_out: Decimal
  held_in: Decimal
  held_out: Decimal
  # False when a line carries no amount in the currency (a foreign account, a line without a rate).
  measurable: bool
  # A line on the account is in debet / kredit (SEK column, whatever the currency): the guard's test for money in / out.
  debits: bool
  credits: bool


def bank_leg_room(lines: Sequence[Mapping[str, Any]], holders: Iterable[BankLegHolder], currency: str) -> BankLegRoom:
  """bankLegRoom: the room on the verifikat's `lines` on the account (only those lines), against the `holders` already on
  that account, in `currency`."""
  zero = Decimal(0)
  amounts = [ledger_line_amount_in(line, currency) for line in lines]
  measured = [a for a in amounts if a is not None]
  held = [h.amount for h in holders]
  return BankLegRoom(
    booked_in=round_ore(sum((a for a in measured if a > 0), zero)),
    booked_out=round_ore(sum((a for a in measured if a <= 0), zero)),
    held_in=round_ore(sum((a for a in held if a > 0), zero)),
    held_out=round_ore(sum((a for a in held if a <= 0), zero)),
    measurable=len(measured) == len(amounts),
    debits=any(Decimal(str(line.get("debit_amount") or 0)) > 0 for line in lines),
    credits=any(Decimal(str(line.get("credit_amount") or 0)) > 0 for line in lines),
  )


def books_direction(room: BankLegRoom, amount: Decimal) -> bool:
  """booksDirection: does the verifikat book anything on the account in the row's direction? A deposit needs a line in
  debet, a payout a line in kredit, a zero row any line. A row it answers no for is refused at the write whatever the
  room, so every door asks it first and refuses with BANK_ANCHOR_REFUSED."""
  x = round_ore(amount)
  if x > 0:
    return room.debits
  if x < 0:
    return room.credits
  return room.debits or room.credits


def _js(amount: Any) -> str:
  """A number in a template literal."""
  return js_number(float(amount))


def bank_leg_direction_message(*, voucher_label: str, account_number: str, amount: Decimal) -> str:
  """bankLegDirectionMessage: the refusal for a row the verifikat books nothing for in its direction."""
  value = round_ore(amount)
  side = "ingen insättning (debet)" if value > 0 else "inget uttag (kredit)"
  return (
    f"Verifikat {voucher_label} bokför {side} på {account_number}, så transaktionen på {_js(value)} kan inte kopplas dit: "
    + "en insättning ska stå i debet på bankkontot och ett uttag i kredit. Är den en egen affärshändelse, bokför den som ett eget verifikat. "
    + "Bokför verifikatet flera transaktioner netto (till exempel en Stripe-utbetalning med avgifter), "
    + f"rätta det så att insättningarna står i debet och uttagen i kredit på {account_number}; då ryms alla transaktionerna."
  )


@dataclass(frozen=True, slots=True)
class BankLegVerdict:
  fits: bool
  # Set when it does not fit: what the verifikat books in the row's direction and what is left (None: not measurable),
  # and what other rows already hold of it.
  booked: Decimal | None = None
  held: Decimal = Decimal(0)
  remaining: Decimal | None = None


def fits_bank_leg(room: BankLegRoom, amount: Decimal, overrun: Decimal | None = None) -> BankLegVerdict:
  """fitsBankLeg: does a row of `amount` fit in what the verifikat has left in its direction? `overrun` widens the room by
  a signed amount explained in the same act (the residual verifikat residual.py books right after the link).

  The first row in a direction fits whatever its size (an öresavrundning shows on the status card), and so does a row the
  verifikat books nothing for (books_direction refuses that one by its own code). A verifikat whose amounts cannot be
  expressed in the row's currency takes its first row and refuses the next one in the same direction."""
  x = round_ore(amount)
  if abs(x) < _ZERO:
    return BankLegVerdict(True)
  incoming = x > 0
  held = room.held_in if incoming else room.held_out
  if abs(held) < _ZERO:
    return BankLegVerdict(True)
  if not room.measurable:
    return BankLegVerdict(False, None, held, None)
  booked = room.booked_in if incoming else room.booked_out
  if abs(booked) < _ZERO:
    return BankLegVerdict(True)
  allowance = overrun if overrun and (overrun > 0) == incoming else Decimal(0)
  remaining = round_ore(booked - held + allowance)
  fits = x <= remaining + BANK_LEG_ROOM_TOLERANCE if incoming else x >= remaining - BANK_LEG_ROOM_TOLERANCE
  return BankLegVerdict(True) if fits else BankLegVerdict(False, booked, held, remaining)


def bank_leg_consumed_message(*, voucher_label: str, account_number: str, amount: Decimal, verdict: BankLegVerdict, row_count: int = 1) -> str:
  """bankLegConsumedMessage: the refusal for a row that does not fit. `row_count` > 1: the rows of one bulk link, refused
  together at their sum."""
  value = _js(round_ore(amount))
  if verdict.booked is None:
    return (
      f"Verifikat {voucher_label} saknar belopp i transaktionens valuta på {account_number}, och en annan transaktion är redan kopplad till det "
      + f"({_js(verdict.held)}). Transaktionen på {value} kan inte kopplas dit också. Är den en egen affärshändelse, bokför den som ett eget verifikat. "
      + "Är den andra kopplingen fel, koppla bort den transaktionen först."
    )
  rows = (
    f"De {row_count} transaktionerna på sammanlagt {value} ryms inte i verifikatet. Är de egna affärshändelser, bokför dem som egna verifikat."
    if row_count > 1
    else f"Transaktionen på {value} ryms inte i verifikatet. Är den en egen affärshändelse, bokför den som ett eget verifikat."
  )
  return (
    f"Verifikat {voucher_label} bokför {_js(verdict.booked)} på {account_number}, och {_js(verdict.held)} av det är redan kopplat till andra transaktioner "
    + f"(kvar: {_js(verdict.remaining)}). {rows} Är den andra kopplingen fel, koppla bort den transaktionen först."
  )
