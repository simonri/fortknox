"""Fixed-asset notes read from the ledger where the asset register does not reach
(src/lib/bokslut/arsredovisning/ledger-fixed-asset-notes.ts; ÅRL 5 kap. 8 §):
  - finansiella anläggningstillgångar (BAS 13xx): per balance sheet post, the anskaffningsvärde at the start of the year,
    what came in and went out, and the accumulated nedskrivningar with the year's change;
  - nedskrivningar of immateriella and materiella anläggningstillgångar (the "Ackumulerade nedskrivningar" accounts
    10x8-12x8) that were booked OUTSIDE the anläggningsregister: by hand, or before Accounted. A write-down posted through
    the register is in the register roll-forward (anlaggningstillgangar_note.py); here each account shows only what the
    register did not book (register_write_downs_by_account), so no nedskrivning is disclosed twice (ÅRL 5 kap. 8 § p. 5).

Pure, from the year's FULL trial balance. An account is an impairment account when its name says so ("nedskrivning"), as in
BAS (1018, 1118, 1318, 1369, ...): the register cannot carry these and the chart is the only source that names them.
"""

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Literal

from api.annual_report.ixbrl.k2_mapper import BR_SECTION_CONCEPTS, K2_BR_MAPPINGS
from api.annual_report.pdf_format import format_note_kronor
from api.annual_report.trial_balance import TrialBalanceRow, amount, net
from api.annual_report.types import NoteEntry
from api.closing.asset_write_downs import WriteDownMovement
from api.money import Number, round_ore
from api.reports.sign_reclassification import is_in_ranges

type PostOfAccount = Callable[[str], str | None]
# What the register booked on one write-down account in the year, by account number.
type RegisteredWriteDowns = Mapping[str, WriteDownMovement]

_ZERO = Decimal(0)
_HALF_ORE = Decimal("0.005")

_POST_LABELS = {
  "AndelarKoncernforetag": "Andelar i koncernföretag",
  "FordringarKoncernforetagLangfristiga": "Fordringar hos koncernföretag",
  "AndelarIntresseforetagGemensamtStyrdaForetag": "Andelar i intresseföretag och gemensamt styrda företag",
  "FordringarIntresseforetagGemensamtStyrdaForetagLangfristiga": "Fordringar hos intresseföretag och gemensamt styrda företag",
  "AgarintressenOvrigaForetag": "Ägarintressen i övriga företag",
  "FordringarOvrigaForetagAgarintresseLangfristiga": "Fordringar hos övriga företag som det finns ett ägarintresse i",
  "AndraLangfristigaVardepappersinnehav": "Andra långfristiga värdepappersinnehav",
  "LanDelagareNarstaende": "Lån till delägare eller närstående",
  "AndraLangfristigaFordringar": "Andra långfristiga fordringar",
}

_IMPAIRMENT_NAME = re.compile(r"nedskrivning", re.IGNORECASE)
_DEPRECIATION_NAME = re.compile(r"avskrivning", re.IGNORECASE)
_COMBINED_NAME = re.compile(r"av-\s*och\s*nedskrivning", re.IGNORECASE)


def _name(row: TrialBalanceRow) -> str:
  return row["account_name"] or ""


def _is_impairment(row: TrialBalanceRow) -> bool:
  return _IMPAIRMENT_NAME.search(_name(row)) is not None


def _moved(row: TrialBalanceRow) -> bool:
  return any(abs(amount(row, key)) >= _HALF_ORE for key in ("opening_debit", "opening_credit", "period_debit", "period_credit"))


@dataclass(frozen=True)
class _Movement:
  opening: Decimal
  increase: Decimal
  decrease: Decimal
  closing: Decimal


def _sum_movement(rows: Sequence[TrialBalanceRow]) -> _Movement:
  return _Movement(
    opening=sum((net(row, "opening") for row in rows), _ZERO),
    increase=sum((amount(row, "period_debit") for row in rows), _ZERO),
    decrease=-sum((amount(row, "period_credit") for row in rows), _ZERO),
    closing=sum((net(row, "closing") for row in rows), _ZERO),
  )


def _fmt(kronor: Number) -> str:
  return f"{format_note_kronor(kronor)} kr"


def build_financial_fixed_assets_note(rows: Sequence[TrialBalanceRow], note_number: int) -> NoteEntry | None:
  """The note on finansiella anläggningstillgångar, or None when the year has none."""
  # Uppskjuten skattefordran (1370-1379) is a post of its own under K3 and is disclosed with deferred tax (K3 kapitel 29),
  # not as a holding.
  financial = [row for row in rows if not "1370" <= row["account_number"] <= "1379" and _moved(row)]
  blocks: list[str] = []
  for mapping in K2_BR_MAPPINGS:
    if mapping.concept not in BR_SECTION_CONCEPTS["finansiella_anlaggningstillgangar"]:
      continue
    in_post = [row for row in financial if is_in_ranges(row["account_number"], mapping.ranges)]
    if not in_post:
      continue
    cost = _sum_movement([row for row in in_post if not _is_impairment(row)])
    impairment = _sum_movement([row for row in in_post if _is_impairment(row)])
    lines = [
      _POST_LABELS[mapping.concept],
      f"  Ingående anskaffningsvärde: {_fmt(cost.opening)}",
      f"  Tillkommande: {_fmt(cost.increase)}",
      f"  Avgående: {_fmt(cost.decrease)}",
      f"  Utgående anskaffningsvärde: {_fmt(cost.closing)}",
    ]
    if impairment.opening or impairment.increase or impairment.decrease:
      lines += [
        f"  Ingående nedskrivningar: {_fmt(impairment.opening)}",
        f"  Årets nedskrivningar: {_fmt(impairment.decrease)}",
        f"  Återförda och avgående nedskrivningar: {_fmt(impairment.increase)}",
        f"  Utgående nedskrivningar: {_fmt(impairment.closing)}",
      ]
    lines.append(f"  Utgående redovisat värde: {_fmt(cost.closing + impairment.closing)}")
    blocks.append("\n".join(lines))
  if not blocks:
    return None
  return {"number": note_number, "title": "Finansiella anläggningstillgångar", "body": "\n\n".join(blocks)}


@dataclass(frozen=True)
class WriteDownsOutsideRegister:
  """Nedskrivningar booked outside the register, on one write-down account or summed over a post's (positive amounts)."""

  opening: Decimal = _ZERO
  written: Decimal = _ZERO
  released: Decimal = _ZERO
  closing: Decimal = _ZERO
  # The accounts of a post's sum: the ledger note leaves them to the post's table.
  accounts: tuple[str, ...] = ()

  def _parts(self) -> tuple[Decimal, ...]:
    return (self.opening, self.written, self.released, self.closing)

  def is_nothing(self) -> bool:
    return all(abs(value) < _HALF_ORE for value in self._parts())

  def adds_up_as_write_down(self) -> bool:
    return all(value >= -_HALF_ORE for value in self._parts())

  def has_both_movements(self) -> bool:
    """A post whose write-down accounts were both credited and debited beyond the register: the vouchers must say why."""
    return self.written >= _HALF_ORE and self.released >= _HALF_ORE


def _is_tangible_impairment_account(row: TrialBalanceRow) -> bool:
  return "1000" <= row["account_number"] < "1300" and _is_impairment(row)


def _remainder_of(row: TrialBalanceRow, registered: RegisteredWriteDowns) -> WriteDownsOutsideRegister:
  """What one write-down account holds beyond what the register booked on it."""
  booked = registered.get(row["account_number"]) or WriteDownMovement(_ZERO, _ZERO, _ZERO, _ZERO, _ZERO)
  return WriteDownsOutsideRegister(
    opening=round_ore(-net(row, "opening") - booked.opening),
    written=round_ore(amount(row, "period_credit") - booked.written_down),
    released=round_ore(amount(row, "period_debit") - booked.reversed - booked.disposed),
    closing=round_ore(-net(row, "closing") - booked.closing),
  )


def _outside_register(rows: Iterable[TrialBalanceRow], registered: RegisteredWriteDowns) -> list[tuple[str, WriteDownsOutsideRegister]]:
  """The ledger's write-down accounts of 1000-1299 less what the register booked on them, by account name. An account whose
  remainder does not add up as a write-down (the register holds more than the ledger) is left out: the note cannot show it,
  and the asset note's tie-out reports it instead."""
  remainders = [(row["account_name"], _remainder_of(row, registered)) for row in rows if _is_tangible_impairment_account(row)]
  return [(name, remainder) for name, remainder in remainders if not remainder.is_nothing() and remainder.adds_up_as_write_down()]


def write_downs_outside_register_by_post(
  rows: Sequence[TrialBalanceRow], registered: RegisteredWriteDowns, post_of_account: PostOfAccount
) -> dict[str, WriteDownsOutsideRegister]:
  """The same remainder summed per balance sheet post, for the K2 note: its table per post shows every nedskrivning of the
  post, the register's and what the ledger holds beyond it (k2_fixed_asset_note.py). Summed over the post and judged there,
  not per account: a balance the register holds on one write-down account of the post and the ledger on another nets out,
  and the post then keeps its accounts with nothing beyond the register, so the ledger note does not show the same
  nedskrivning again. A post whose sum does not add up as a write-down is left out: its accounts stay with the ledger note,
  account by account as above, and the tie-out reports the rest.

  `written` and `released` are the year's credits and debits on the accounts: a movement between two of them, and a voucher
  with its storno, are in both (without_internal_movements takes them out)."""
  sums: dict[str, WriteDownsOutsideRegister] = {}
  differs: set[str] = set()

  def add(account: str, remainder: WriteDownsOutsideRegister) -> None:
    post = post_of_account(account)
    if not post:
      return
    if not remainder.is_nothing():
      differs.add(post)
    total = sums.get(post, WriteDownsOutsideRegister())
    sums[post] = WriteDownsOutsideRegister(
      round_ore(total.opening + remainder.opening),
      round_ore(total.written + remainder.written),
      round_ore(total.released + remainder.released),
      round_ore(total.closing + remainder.closing),
      (*total.accounts, account),
    )

  for row in rows:
    if _is_tangible_impairment_account(row):
      add(row["account_number"], _remainder_of(row, registered))
  # An account the register wrote down on that the trial balance does not list (nothing on it any more): the ledger holds
  # nothing there, and what the register holds must still be taken off the post's other accounts. An account that is listed
  # is read by its name only, as everywhere here: one the company named itself may hold avskrivningar too.
  on_ledger = {row["account_number"] for row in rows}
  for account in registered:
    if account not in on_ledger:
      add(account, _remainder_of({"account_number": account, "account_name": ""}, registered))
  return {post: total for post, total in sums.items() if post in differs and total.adds_up_as_write_down()}


@dataclass(frozen=True)
class WriteDownVoucherLine:
  account_number: str
  debit: Decimal
  credit: Decimal


@dataclass(frozen=True)
class WriteDownVoucher:
  """A year's verifikat as far as the write-down accounts need it."""

  id: str
  # The verifikat this one reverses (a storno), or None.
  reverses_id: str | None
  # 'opening_balance' marks a year's ingående balans, which is no movement of the year.
  source_type: str | None
  lines: Sequence[WriteDownVoucherLine]


def without_internal_movements(outside: Mapping[str, WriteDownsOutsideRegister], vouchers: Sequence[WriteDownVoucher]) -> dict[str, WriteDownsOutsideRegister]:
  """The posts' write-downs beyond the register without the movements that are neither a nedskrivning nor an återföring, read
  from the year's verifikat on the write-down accounts:
    - a verifikat that moves a balance from one write-down account of a post to another. Only the part its own lines prove:
      what it credited the write-down accounts beyond what its other lines debit (a nedskrivning has its cost, or the asset
      it came with, on the debit side). A verifikat that books a nedskrivning on one account and an återföring on another,
      each against the result, moves nothing and keeps both;
    - a verifikat and its storno, both in the year, cancel each other (a write-down posted through the register and reversed
      again is in the ledger twice and in the register not at all).
  Both are in the accounts' credits and in their debits, and the post's table would otherwise show them as a nedskrivning and
  an återföring of the same amount. A year's ingående balans is no movement and is not read."""
  result: dict[str, WriteDownsOutsideRegister] = {}
  for post, total in outside.items():
    # Per verifikat: what it credited and debited on the post's write-down accounts once a movement between them is taken
    # out.
    kept: dict[str, tuple[Decimal, Decimal]] = {}
    internal = _ZERO
    for voucher in vouchers:
      if voucher.source_type == "opening_balance":
        continue
      own = [line for line in voucher.lines if line.account_number in total.accounts]
      debit, credit = sum((line.debit for line in own), _ZERO), sum((line.credit for line in own), _ZERO)
      other_debit = sum((line.debit for line in voucher.lines if line.account_number not in total.accounts), _ZERO)
      between = max(_ZERO, min(debit, credit - other_debit))
      internal += between
      kept[voucher.id] = (credit - between, debit - between)
    for storno in vouchers:
      if storno.reverses_id in kept and storno.id in kept:
        (was_credit, was_debit), (undone_credit, undone_debit) = kept[storno.reverses_id], kept[storno.id]
        internal += min(was_credit, undone_debit) + min(was_debit, undone_credit)
    taken = round_ore(min(internal, total.written, total.released))
    result[post] = replace(total, written=round_ore(total.written - taken), released=round_ore(total.released - taken))
  return result


@dataclass(frozen=True)
class PostGrossMovement:
  """What the accounts of one balance sheet post moved in the year, gross."""

  # The year's net debit on the post's anskaffningskonton: what raised the booked anskaffningsvärden.
  cost: Decimal = _ZERO
  # The year's net credit on its accounts of accumulated avskrivningar: what raised them. None when one of those accounts
  # also holds nedskrivningar, so the two cannot be told apart.
  depreciation: Decimal | None = _ZERO


def gross_movements_by_post(
  rows: Iterable[TrialBalanceRow], post_of_account: PostOfAccount, *, accumulated_accounts: AbstractSet[str], write_down_accounts: AbstractSet[str]
) -> dict[str, PostGrossMovement]:
  """The year's movement on each post's accounts of 1000-1299, split in anskaffningsvärden and accumulated avskrivningar: the
  evidence a stated omräkningsdifferens needs (stated_translation_issues). An account holds accumulated avskrivningar when the
  register depreciates an asset on it or its name says so; a write-down account (by name, or one the register wrote down on)
  is neither, its movements are read on their own; every other account of the post holds anskaffningsvärden."""
  movements: dict[str, PostGrossMovement] = {}
  for row in rows:
    account = row["account_number"]
    if not "1000" <= account < "1300":
      continue
    post = post_of_account(account)
    if not post:
      continue
    movement = movements.setdefault(post, PostGrossMovement())
    write_down = _is_impairment(row) or account in write_down_accounts
    accumulated = account in accumulated_accounts or _DEPRECIATION_NAME.search(_name(row)) is not None
    if (write_down and accumulated) or _COMBINED_NAME.search(_name(row)):
      movements[post] = replace(movement, depreciation=None)
    elif accumulated:
      if movement.depreciation is not None:
        movements[post] = replace(movement, depreciation=round_ore(movement.depreciation - net(row, "period")))
    elif not write_down:
      movements[post] = replace(movement, cost=round_ore(movement.cost + net(row, "period")))
  return movements


def tangible_impairment_balance(
  rows: Iterable[TrialBalanceRow], registered: RegisteredWriteDowns | None = None, at: Literal["opening", "closing"] = "closing"
) -> Decimal:
  """Accumulated nedskrivningar of immateriella and materiella anläggningstillgångar (1000-1299) booked outside the register,
  net debit: what the asset note discloses from the ledger next to the register roll-forward, at the end of the year or at
  its start."""
  return round_ore(-sum((getattr(row, at) for _, row in _outside_register(rows, registered or {})), _ZERO))


def build_tangible_impairment_note(rows: Iterable[TrialBalanceRow], note_number: int, registered: RegisteredWriteDowns | None = None) -> NoteEntry | None:
  """The note on nedskrivningar of immateriella and materiella anläggningstillgångar booked outside the register, or None
  without any."""
  registered = registered or {}
  blocks = [
    "\n".join(
      (
        name,
        f"  Ingående nedskrivningar: {_fmt(-row.opening)}",
        f"  Årets nedskrivningar: {_fmt(-row.written)}",
        f"  Återförda och avgående nedskrivningar: {_fmt(row.released)}",
        f"  Utgående nedskrivningar: {_fmt(-row.closing)}",
      )
    )
    for name, row in _outside_register(rows, registered)
  ]
  if not blocks:
    return None
  body = "\n\n".join(blocks)
  if any(not movement.is_nothing() for movement in registered.values()):
    body = (
      "Nedskrivningar som bokförts utanför anläggningsregistret. Nedskrivningar som bokförts genom registret redovisas i noten Anläggningstillgångar."
      + f"\n\n{body}"
    )
  return {"number": note_number, "title": "Nedskrivningar av anläggningstillgångar", "body": body}
