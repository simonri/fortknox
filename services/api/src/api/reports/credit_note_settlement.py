"""A kreditfaktura's credit used to pay another invoice (port of src/lib/reports/credit-note-settlement.ts; crm#1059).

A credit note books its credit on its own verifikat (Cr 1510). To set that credit off against a later invoice, the user
links the verifikat to the invoice: the invoice gets a payment row naming the verifikat, and no new verifikat is needed
because 1510 already nets the two. Nothing on the credit note changes, so read as total - paid_amount it kept its whole
credit and the kundreskontra counted it twice. The payment row is the record of the set-off: the reskontra readers derive
the credit used from it, so credit notes already linked come out right without a data change.

A link is one `credit_links` item get_ar_ledger_invoices attaches to the credit note: {invoice_id, journal_entry_id,
amount, currency, payment_exchange_rate, payment_date, invoice: {invoice_date} | None}.
"""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.bookkeeping.ledger_line_amount import document_currency
from api.money import round_ore, to_double

_ZERO = Decimal(0)


def _decimal(value: Any) -> Decimal:
  return _ZERO if value is None else Decimal(str(value))


def _used_on(link: Mapping[str, Any]) -> str:
  """The date the credit counts as used: the payment row carries the credit note's own date, but the set-off cannot come
  before the invoice it pays exists. Until then 1510 still held the credit."""
  invoice_date = (link.get("invoice") or {}).get("invoice_date") or ""
  return invoice_date if invoice_date > link["payment_date"] else link["payment_date"]


def _credit_used_by(link: Mapping[str, Any], note: Mapping[str, Any]) -> Decimal | None:
  """The credit one payment row used, in the credit note's currency, never more than the credit note's credit:
  - the kronor fallback for a foreign invoice (payment_exchange_rate set) settles with the whole credit;
  - an amount in the credit note's own currency: as it stands;
  - kronor against a foreign credit note: at the credit note's own rate.
  Any other pair cannot be read and uses nothing (None)."""
  credit = abs(_decimal(note.get("total")))
  if link.get("payment_exchange_rate") is not None:
    return credit
  amount = _decimal(link.get("amount"))
  link_currency = document_currency(link.get("currency"))
  if link_currency == document_currency(note.get("currency")):
    return min(credit, amount)
  rate = _decimal(note.get("exchange_rate"))
  # The TS's double quotient.
  return min(credit, round_ore(to_double(amount) / to_double(rate))) if link_currency == "SEK" and rate > 0 else None


def credit_note_credit_used(rows: Iterable[Mapping[str, Any]], as_of_date: str | None = None) -> dict[str, Decimal]:
  """creditNoteCreditUsed: the credit each credit note in `rows` has used to pay other invoices, in its own currency, by
  credit note id. Rows that are not credit notes with a verifikat are ignored. With an `as_of_date` only the set-offs made
  by then count.

  A verifikat that books more than one credit note cannot say whose credit a link used, so those keep their whole credit.
  The issuer posts one verifikat per credit note; only imported data could share one."""
  note_by_entry: dict[str, Mapping[str, Any] | None] = {}
  links_by_entry: dict[str, Sequence[Mapping[str, Any]]] = {}
  for row in rows:
    entry_id = row.get("journal_entry_id")
    if not entry_id or not is_credit_note_document(row):
      continue
    note_by_entry[entry_id] = None if entry_id in note_by_entry else row
    links_by_entry.setdefault(entry_id, row.get("credit_links") or [])

  used: dict[str, Decimal] = {}
  for entry_id, note in note_by_entry.items():
    if note is None:
      continue
    for link in links_by_entry[entry_id]:
      if note["id"] == link["invoice_id"] or (as_of_date and _used_on(link) > as_of_date):
        continue
      credit = _credit_used_by(link, note)
      if credit is not None:
        used[note["id"]] = round_ore(used.get(note["id"], _ZERO) + credit)
  return used


def outstanding_with_credit_used(outstanding: Decimal, used: Decimal | None) -> Decimal:
  """outstandingWithCreditUsed: a register row's outstanding with the credit it used added back. No clamp at zero: one
  verifikat can pay two invoices, and the credit note then reads positive by the credit used twice, which keeps the
  reskontra equal to 1510 and shows the double use on its row."""
  return round_ore(outstanding + used) if used else outstanding
