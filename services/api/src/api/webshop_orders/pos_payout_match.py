"""Which bank rows are the till's card and Swish money arriving (port of src/lib/pos-sales/payout-match.ts).

A booked kassa day debits card and Swish to the clearing account (1686 by default, pos_settings). The money then reaches the bank
as ordinary rows that nothing linked to the day, so a row booked as sales counts the revenue twice. This module says which rows are
that money, so they can be proposed against the clearing account. Pure: pos_payout_proposals reads the days and the rows and turns
a match into a proposal. Nothing provider- or bank-specific: it works off the day model every POS provider delivers (tenders,
receipts) and the row's date and amount.

Swish. The bank shows every Swish payment as its own row, for exactly what the receipt took (gross + tips), dated the day it was
paid or the next banking day. A row matches one Swish receipt to the öre, paid 0 to SWISH_MAX_LAG_DAYS days before the row: a
weekend lands on Monday (lag 2 or 3), and the longest Swedish run of non-banking days (Christmas Eve to the Sunday after, or
Easter) puts five days between a payment and its booking date. The closest receipt wins, each receipt at most once, and rows
already booked against the tender account claim theirs first.

Card. The acquirer pays one row per batch, one to a few banking days after the business day. Payouts run a little under the day's
card tender (in the data this was built from 98.8 % to 99.4 %: the batch closes before the restaurant's business day does, so its
tail lands in the next payout) and now and then above it (up to about +4.6 %, the next payout catching that tail up); over weeks
they sum to the card total, so fees are not netted. Friday and Saturday arrive together on Monday. A row fits either

- the card tender of one to CARD_MAX_RUN_DAYS consecutive open days, the last of them CARD_MIN_LAG_DAYS to CARD_MAX_LAG_DAYS before
  the row, within CARD_RUN_FIT (0.98 to 1.01 of the days: a 0.8 point margin under the lowest ratio seen, a small catch-up above),
  or
- the running open card balance up to such a day (every day's unpaid part, tails included), within CARD_BALANCE_FIT (0.98 to 1.005:
  what is open less the newest day's own tail of about 1 %, never more than is open, and never looser than the days fit
  underneath). This is what catches the larger payouts.

The days fit is preferred: it names the days. A fit is a proposal for a person to review, never more. Rows are taken in date order,
booked ones first on a date, and each fit pays its days off (oldest first), so a day is paid once. A row that fits nothing pays
nothing off: a payout for days before the window, or a booking nobody can explain, must not shift every later fit.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from api.common.dates import days_between_iso
from api.money import round_ore, to_double

SWISH_MAX_LAG_DAYS = 5
"""Days between a Swish payment and the bank row it arrives as, inclusive."""
CARD_MIN_LAG_DAYS = 1
"""Days between a card business day and its payout, with CARD_MAX_LAG_DAYS."""
CARD_MAX_LAG_DAYS = 5
CARD_MAX_RUN_DAYS = 3
"""Days one card payout may cover (Friday, Saturday and Sunday on Monday)."""
CARD_MAX_RUN_SPAN_DAYS = 7
"""The oldest day a payout's run may start on, in days before the row."""
CARD_RUN_FIT = (0.98, 1.01)
"""Payout over the run's open card tender. Fits are ratios of doubles, as in the TS: at the exact edge of the band the double decides."""
CARD_BALANCE_FIT = (0.98, 1.005)
"""Payout over the open card balance up to a day."""
CARD_OPEN_SHARE = Decimal("0.5")
"""A day is open while at least this share of its card tender is unpaid."""

_SCORE_TOLERANCE = 1e-9


@dataclass(frozen=True, slots=True)
class PayoutCardDay:
  day_id: str
  connection_id: str
  business_date: str
  card: Decimal
  """The day's card tender, tips included."""


@dataclass(frozen=True, slots=True)
class PayoutSwishReceipt:
  day_id: str
  connection_id: str
  business_date: str
  number: str
  paid_on: str
  """The Swedish calendar date the receipt was paid on."""
  amount: Decimal
  """gross + tips: what the bank receives."""


@dataclass(frozen=True, slots=True)
class PayoutBankRow:
  id: str
  date: str
  amount: Decimal
  booked: bool
  """Already booked against the tender account: it pays its receipt or days off first, and is never proposed."""
  swish: bool
  """May be the Swish payment of one receipt (an open row: on a rail Swish arrives on)."""
  card: bool
  """May be a card payout (an open row: no counterparty name, on a rail a payout arrives on)."""


@dataclass(frozen=True, slots=True)
class SwishMatch:
  connection_id: str
  day_id: str
  business_date: str
  receipt_number: str
  expected: Decimal


@dataclass(frozen=True, slots=True)
class CardMatch:
  fit: Literal["days", "balance"]
  connection_id: str
  day_ids: list[str]
  business_dates: list[str]
  expected: Decimal


type PayoutMatch = SwishMatch | CardMatch


@dataclass(slots=True)
class _OpenDay:
  day_id: str
  connection_id: str
  business_date: str
  card: Decimal
  open: Decimal

  @property
  def is_open(self) -> bool:
    return self.open > 0 and self.open >= self.card * CARD_OPEN_SHARE


@dataclass(frozen=True, slots=True)
class _CardFit:
  fit: Literal["days", "balance"]
  connection_id: str
  days: list[_OpenDay]
  """The days the fit names (the run, or every day up to the cut)."""
  expected: Decimal
  score: float

  def beats(self, other: "_CardFit | None") -> bool:
    if other is None or self.score < other.score - _SCORE_TOLERANCE:
      return True
    if abs(self.score - other.score) > _SCORE_TOLERANCE:
      return False
    if len(self.days) != len(other.days):
      return len(self.days) < len(other.days)
    return self.days[-1].business_date > other.days[-1].business_date


def _fit_on_connection(days: Sequence[_OpenDay], row: PayoutBankRow) -> _CardFit | None:
  """The best fit of `row` against one connection's days (ascending), or None."""
  amount = to_double(row.amount)
  best: _CardFit | None = None

  def lag_of(day: _OpenDay) -> int | float:
    return days_between_iso(day.business_date, row.date)

  payable = [CARD_MIN_LAG_DAYS <= lag_of(day) <= CARD_MAX_LAG_DAYS for day in days]

  for end, last in enumerate(days):
    if not payable[end] or not last.is_open:
      continue
    total = Decimal(0)
    for start in range(end, max(end - CARD_MAX_RUN_DAYS, -1), -1):
      first = days[start]
      if not first.is_open or lag_of(first) > CARD_MAX_RUN_SPAN_DAYS:
        break
      total = round_ore(total + first.open)
      ratio = amount / to_double(total)
      if not CARD_RUN_FIT[0] <= ratio <= CARD_RUN_FIT[1]:
        continue
      fit = _CardFit("days", first.connection_id, list(days[start : end + 1]), total, abs(1 - ratio))
      if fit.beats(best):
        best = fit
  if best is not None:
    return best

  balance = Decimal(0)
  for cut, day in enumerate(days):
    balance = round_ore(balance + day.open)
    if not payable[cut] or balance <= 0:
      continue
    ratio = amount / to_double(balance)
    if not CARD_BALANCE_FIT[0] <= ratio <= CARD_BALANCE_FIT[1]:
      continue
    fit = _CardFit("balance", day.connection_id, [d for d in days[: cut + 1] if d.open > 0], balance, abs(1 - ratio))
    if fit.beats(best):
      best = fit
  return best


def _pay_off(days: Sequence[_OpenDay], amount: Decimal) -> Decimal:
  """Pay `amount` off `days` oldest first, never below zero; what is left over is returned."""
  left = round_ore(amount)
  for day in days:
    if left <= 0:
      break
    take = min(day.open, left)
    day.open = round_ore(day.open - take)
    left = round_ore(left - take)
  return left


def _match_swish(receipts: Sequence[PayoutSwishReceipt], ordered: Sequence[PayoutBankRow], matches: dict[str, PayoutMatch]) -> set[str]:
  """One receipt per row, to the öre. Answers the rows that took one, booked rows included."""
  pool: dict[Decimal, list[PayoutSwishReceipt]] = {}
  for receipt in receipts:
    if receipt.amount > 0:
      pool.setdefault(round_ore(receipt.amount), []).append(receipt)
  taken: set[str] = set()
  for row in [*(r for r in ordered if r.booked and r.swish), *(r for r in ordered if not r.booked and r.swish)]:
    unclaimed = pool.get(round_ore(row.amount), [])
    candidates = [r for r in unclaimed if 0 <= days_between_iso(r.paid_on, row.date) <= SWISH_MAX_LAG_DAYS]
    if not candidates:
      continue
    receipt = min(candidates, key=lambda r: (days_between_iso(r.paid_on, row.date), r.business_date, r.number, r.day_id))
    # By identity: two receipts may read the same.
    pool[round_ore(row.amount)] = [r for r in unclaimed if r is not receipt]
    taken.add(row.id)
    if not row.booked:
      matches[row.id] = SwishMatch(receipt.connection_id, receipt.day_id, receipt.business_date, receipt.number, round_ore(receipt.amount))
  return taken


def _match_card(card_days: Sequence[PayoutCardDay], rows: Sequence[PayoutBankRow], matches: dict[str, PayoutMatch]) -> None:
  """The days or the open balance a payout fits."""
  by_connection: dict[str, list[_OpenDay]] = {}
  for d in card_days:
    if d.card > 0:
      card = round_ore(d.card)
      by_connection.setdefault(d.connection_id, []).append(_OpenDay(d.day_id, d.connection_id, d.business_date, card, card))
  for days in by_connection.values():
    days.sort(key=lambda d: d.business_date)

  for row in rows:
    best: _CardFit | None = None
    for connection_id in sorted(by_connection):
      fit = _fit_on_connection(by_connection[connection_id], row)
      if fit is None:
        continue
      if best is None or (fit.fit == "days" and best.fit == "balance") or (fit.fit == best.fit and fit.score < best.score - _SCORE_TOLERANCE):
        best = fit
    if best is None:
      continue
    left = _pay_off(best.days, row.amount)
    # A run paid above its days: the rest pays off the older tails.
    if left > 0 and best.fit == "days":
      first_date = best.days[0].business_date
      _pay_off([d for d in by_connection[best.connection_id] if d.business_date < first_date], left)
    if not row.booked:
      matches[row.id] = CardMatch(best.fit, best.connection_id, [d.day_id for d in best.days], [d.business_date for d in best.days], best.expected)


def match_pos_payouts(*, card_days: Sequence[PayoutCardDay], receipts: Sequence[PayoutSwishReceipt], rows: Sequence[PayoutBankRow]) -> dict[str, PayoutMatch]:
  """The open rows that are the till's money, keyed by row id. Booked rows are taken into account (they pay off what they cleared)
  and never returned."""
  matches: dict[str, PayoutMatch] = {}
  ordered = sorted(rows, key=lambda r: (r.date, not r.booked, r.id))
  swished = _match_swish(receipts, ordered, matches)
  _match_card(card_days, [r for r in ordered if r.id not in swished and r.card and r.amount > 0], matches)
  return matches
