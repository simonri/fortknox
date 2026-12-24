"""The booking-time warning for a typed verifikat that a momsdeklaration already filed would read
(src/lib/vat/voucher-filed-period-warning.ts).

Filing freezes nothing: while the period is open the verifikat posts, and the declaration Skatteverket holds then differs
from the books until a corrected one is filed. The Moms page says it afterwards (filed_period_changes.py). This says it
before, through the confirm-before-posting guard every typed door runs (api.bookkeeping.voucher_warnings_guard), so the
person confirms it or picks another date, and a booking past it leaves a record on the verifikat.

Only a booking that moves a ruta of a filed period is warned about: a warning on every bank fee or salary payment would
teach people to click past the one that matters. Whether the declaration reads a verifikat and which rutor it moves is
voucher_vat_impact.py's decision, the one the staged voucher preview shows. A base ruta counts like a moms ruta: a sale
booked without its moms line still changes ruta 05.

The text says the declaration may need correcting, never that it does: a period filed in another system and marked here
afterwards already holds the events whose history is typed in later, and only the person knows.

A rättelse is judged as the pair it posts: the storno takes the original's lines out on the original's date, and the new
lines go in on the rättelse's date. A rättelse that leaves the moms as it was nets to nothing and is not warned about.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.voucher_block_warnings import VoucherBlockWarningInput
from api.common.invariants.iso_date import is_sane_date_string
from api.money import round_ore
from api.vat.filed_period_for_date import FiledVatPeriod, distinct_filed_vat_periods, filed_vat_periods_of_dates
from api.vat.voucher_vat_impact import VoucherImpactLine, preview_voucher_vat_declaration

# What the text speaks of: a verifikat whose date the person chose (with the way out of picking another date), a bank row
# booked on the date the bank gave it, where there is no date to pick, or a booking that is neither one row nor a typed
# verifikat (a samlingsverifikat over several rows, an underlag booked from Inkorgen).
type FiledPeriodWarningSubject = Literal["voucher", "bank_row", "booking"]


class FiledPeriodChange(FiledVatPeriod):
  rutor_change: dict[str, Decimal]  # Ruta -> signed change as filed, only the rutor that move.


def describe_filed_periods(periods: Sequence[FiledVatPeriod], locale: Literal["sv", "en"]) -> str:
  """describeFiledPeriods: "2026-Q2 (inlämnad 2026-08-17) och 2026-Q3 (inlämnad 2026-11-11)", for every text that names
  filed periods."""
  filed_word, and_ = ("inlämnad", "och") if locale == "sv" else ("filed", "and")
  named = [f"{p['tax_period']} ({filed_word} {p['filed_on']})" for p in periods]
  return f"{', '.join(named[:-1])} {and_} {named[-1]}" if len(named) > 1 else named[0]


async def filed_period_voucher_warning(
  session: AsyncSession,
  company_id: UUID | str,
  input: VoucherBlockWarningInput,  # noqa: A002 (the TS name)
  subject: FiledPeriodWarningSubject = "voucher",
  *,
  filed: Mapping[str, FiledVatPeriod] | None = None,
) -> dict[str, Any] | None:
  """filedPeriodVoucherWarning: the warning, or None when no date lies in a filed period, the company files no
  momsdeklaration, the declaration would not read the verifikat, or no ruta of a filed period moves. Raises when a read
  fails; the guard decides what a failed check means for the booking.

  A caller judging several verifikat hands in `filed`, the filing record it read once for all their dates."""
  replaces = input.get("replaces")
  # What the booking posts: its own lines in, and for a rättelse the original's lines out. A date not known yet (a rättelse
  # sent without its own date and without its original) asks nothing.
  postings: list[tuple[str, Sequence[VoucherImpactLine], int]] = []
  if is_sane_date_string(input["entry_date"]):
    postings.append((input["entry_date"], input["lines"], 1))
  if replaces and is_sane_date_string(replaces["entry_date"]):
    postings.append((replaces["entry_date"], replaces["lines"], -1))
  if not postings:
    return None

  # The cheap question first: most bookings are dated in no filed period.
  filed_by_date = filed if filed is not None else await filed_vat_periods_of_dates(session, company_id, [date for date, _, _ in postings])
  if not filed_by_date:
    return None

  net: dict[str, dict[str, Decimal]] = {}
  for date, lines, sign in postings:
    period = filed_by_date.get(date)
    if period is None:
      continue
    # The declaration leaves an opening balance on the period's first day out and decides one inside the period only at
    # posting: neither is a change this can name, so both end as "not counted" below.
    impact = await preview_voucher_vat_declaration(session, company_id, entry_date=date, lines=lines, is_opening_balance=input.get("opening_balance") is True)
    if impact["status"] == "unavailable":
      raise RuntimeError("voucher VAT impact unavailable")
    if impact["status"] != "ok" or impact["counted"] is not True:
      continue
    change = net.setdefault(period["tax_period"], {})
    for box, amount in impact["rutor_change"].items():
      change[box] = round_ore(change.get(box, Decimal(0)) + sign * amount)

  changed: list[FiledPeriodChange] = []
  for period in distinct_filed_vat_periods(filed_by_date):
    moved = {box: amount for box, amount in net.get(period["tax_period"], {}).items() if amount != 0}
    if moved:
      changed.append({**period, "rutor_change": moved})
  if not changed:
    return None

  message_sv, message_en = _messages(changed, "rattelse" if replaces else subject)
  return {
    "code": "VAT_PERIOD_ALREADY_FILED",
    "message_sv": message_sv,
    "message_en": message_en,
    "details": {"entry_date": input["entry_date"], "filed_periods": changed},
  }


def _messages(changed: Sequence[FiledPeriodChange], subject: Literal["rattelse", "voucher", "bank_row", "booking"]) -> tuple[str, str]:
  several = len(changed) > 1
  # The books change, not the return Skatteverket holds: what moves is the underlag for it.
  filed_sv = "underlaget för momsdeklarationer som redan är inlämnade" if several else "underlaget för en momsdeklaration som redan är inlämnad"
  filed_en = "the figures behind VAT returns already filed" if several else "the figures behind a VAT return already filed"
  changes_sv = f"ändrar {filed_sv}: {describe_filed_periods(changed, 'sv')}."
  changes_en = f"changes {filed_en}: {describe_filed_periods(changed, 'en')}."
  may_sv = "kan deklarationerna behöva rättas" if several else "kan deklarationen behöva rättas"
  may_en = "the returns may need correcting" if several else "the return may need correcting"
  if subject == "rattelse":
    return f"Rättelsen {changes_sv} Görs rättelsen {may_sv}.", f"The correction {changes_en} If it is made, {may_en}."
  if subject == "bank_row":
    return f"Bokningen {changes_sv} Bokförs raden {may_sv}.", f"The booking {changes_en} If the row is booked, {may_en}."
  if subject == "booking":
    return f"Bokningen {changes_sv} Görs bokningen {may_sv}.", f"The booking {changes_en} If it is made, {may_en}."
  return (
    f"Verifikationen {changes_sv} Bokförs den här {may_sv}. Hör affärshändelsen till en senare period, välj ett datum där i stället.",
    f"The voucher {changes_en} If it is booked here, {may_en}. If the business event belongs to a later period, pick a date there instead.",
  )
