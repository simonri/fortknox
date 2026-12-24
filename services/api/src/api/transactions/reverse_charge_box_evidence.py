"""Whether a learned counterpart's reverse-charge box is known before it books from the row's one click (port of
src/lib/transactions/reverse-charge-box-evidence.ts): reverse_charge_box_unconfirmed on the proposal, read by
direct_booking.

A counterpart learned as one pair stores no box: it replays the EU-service default at 25 % (ruta 21, basis 4535). The box
turns on where the seller is: ruta 21 for a service from a seller in another EU country, ruta 22 for one from a seller
outside the EU (Skatteverket, "Fylla i momsdeklarationen", fält 21 and 22). A pair learned before learning refused a
purchase outside the EU (crm#1028), or learned from the same name's EU purchases, books ruta 21 for a seller the company
has always reported in ruta 22.

The box is confirmed, and the pair books as before, when:
  - its cost account reports the box itself (a BAS basis account such as 4531, or a momskod that reports ruta 20-24): the
    booking takes that account's box, so the default never applies;
  - or every reverse-charge purchase among the company's posted bookings of the counterparty in the precedent window
    (booking_precedent) reported its basis in the box, and at the sats, the pair books, and there is at least one.
Anything else, a failed read included, is unconfirmed: the row opens the review, which shows the box to pick. The agent's
arguments keep plain 'reverse_charge', so the categorize door reads the box off the row's underlag or asks for it.

The posted bookings are read as they stand: one the pair itself booked from one click counts like one a person booked,
since the lines do not say who chose the box.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.chart_vat_treatments import ChartVatTreatments, fetch_chart_vat_treatments
from api.bookkeeping.proposal import business_account, reverse_charge_boxes_of
from api.bookkeeping.vat_entries import (
  ReverseChargeKind,
  cost_account_rc_basis_rate,
  generate_reverse_charge_purchase_lines,
  is_reverse_charge_vat_account,
  reverse_charge_kind_for_basis_account,
  reverse_charge_kind_on_own_account,
)
from api.money import to_double
from api.transactions.booking_precedent import PrecedentBooking, load_booking_precedents

log = structlog.get_logger("transactions/reverse-charge-box-evidence")

type Basis = tuple[ReverseChargeKind, float]
"""A reverse-charge basis as the momsdeklaration buckets it: the box and the sats."""


def _pair_basis(kind: ReverseChargeKind) -> Basis | None:
  """The basis a pair books for `kind`: the basis account generate_reverse_charge_purchase_lines picks."""
  for line in generate_reverse_charge_purchase_lines(base=100, kind=kind):
    basis = reverse_charge_kind_for_basis_account(line["account_number"])
    if basis:
      return basis["kind"], basis["rate"]
  return None


def _default_basis_of_pair(p: Mapping[str, Any], tx: Mapping[str, Any]) -> tuple[Basis, str] | None:
  """The basis a proposal books by default, and its cost account, when it is a learned pair that books reverse charge on a
  cost account that is no basis account; None for anything else. The chart is not read here: an account whose momskod
  reports a box is told apart once the chart is loaded."""
  if p["source"] != "counterparty" or p["booking"]["kind"] != "counterparty" or p.get("line_pattern"):
    return None
  # A refund against the learned purchase already asks (direction_mismatch).
  if p.get("direction_mismatch") or tx["amount"] >= 0:
    return None
  if p.get("vat_treatment") != "reverse_charge":
    return None
  cost = business_account(p)
  if reverse_charge_kind_for_basis_account(cost):
    return None
  boxes = reverse_charge_boxes_of(p)
  basis = _pair_basis(boxes[0]) if len(boxes) == 1 else None
  return (basis, cost) if basis else None


def _bases_of_booking(booking: Mapping[str, Any], chart: ChartVatTreatments) -> set[Basis]:
  """The bases one posted purchase reported: a basis account on the debit side (4535, 4531, 4536 ...), or a cost account
  whose momskod reports ruta 20-24 itself, each with its sats."""
  bases: set[Basis] = set()
  for line in booking["lines"]:
    if not to_double(line["debit"] or 0) > 0:
      continue
    code = chart.get(line["account"])
    own = reverse_charge_kind_on_own_account(line["account"], code)
    rate = cost_account_rc_basis_rate(line["account"], code)
    if own and rate is not None:
      bases.add((own["kind"], rate))
  return bases


def history_confirms_box(bookings: Sequence[PrecedentBooking], kind: ReverseChargeKind, chart: ChartVatTreatments) -> bool:
  """historyConfirmsBox: whether the company's posted bookings of a counterparty confirm a box at the pair's sats: every
  purchase among them that carries reverse-charge moms reported its basis there and nowhere else, and there is at least
  one. Money in (a refund) is not read."""
  basis = _pair_basis(kind)
  return basis is not None and _history_confirms_basis(bookings, basis, chart)


def _history_confirms_basis(bookings: Sequence[PrecedentBooking], basis: Basis, chart: ChartVatTreatments) -> bool:
  purchases = [b for b in bookings if to_double(b["amount"]) < 0 and any(is_reverse_charge_vat_account(line["account"]) for line in b["lines"])]
  return bool(purchases) and all(_bases_of_booking(b, chart) == {basis} for b in purchases)


async def mark_unconfirmed_reverse_charge_boxes(
  session: AsyncSession, company_id: UUID | str, transactions: Sequence[Mapping[str, Any]], proposals: dict[str, list[dict[str, Any]]]
) -> None:
  """markUnconfirmedReverseChargeBoxes: marks reverse_charge_box_unconfirmed on every learned pair whose box the cost
  account and the company's posted bookings do not confirm. The chart and the bookings are read once, and only when such a
  pair is on offer."""
  pending = [(tx, p, *pair) for tx in transactions for p in proposals.get(str(tx["id"])) or [] if (pair := _default_basis_of_pair(p, tx))]
  if not pending:
    return

  rows = list({str(tx["id"]): tx for tx, *_ in pending}.values())
  # A failed chart read is no chart: an empty one would read the history's accounts by their numbers alone, past a momskod
  # that moves the box.
  chart: ChartVatTreatments | None
  try:
    chart = await fetch_chart_vat_treatments(session, company_id)
  except Exception as err:
    log.warning("chart read failed; a learned reverse-charge pair asks for its box", companyId=str(company_id), error=str(err))
    chart = None
  precedents: dict[str, list[PrecedentBooking]]
  try:
    precedents = await load_booking_precedents(session, company_id, rows)
  except Exception as err:
    log.warning("booking precedents read failed; a learned reverse-charge pair asks for its box", companyId=str(company_id), error=str(err))
    precedents = {}

  for tx, p, basis, cost in pending:
    tx_id = str(tx["id"])
    if chart is not None and reverse_charge_kind_on_own_account(cost, chart.get(cost)):
      continue
    if chart is not None and _history_confirms_basis(precedents.get(tx_id) or [], basis, chart):
      continue
    proposals[tx_id] = [{**x, "reverse_charge_box_unconfirmed": True} if x is p else x for x in proposals[tx_id]]
