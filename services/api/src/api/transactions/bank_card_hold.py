"""A card hold in Nordea's booked list (port of src/lib/bank-sync/card-hold.ts, crm#2076; ported early by
banking.delta.07)."""

import re

from api.common.zod import js_trim, js_trim_start

_NORDEA = re.compile(r"nordea(?![A-Za-z0-9_])", re.IGNORECASE | re.ASCII)


def is_nordea_card_hold(bank_name: str | None, description: str) -> bool:
  """isNordeaCardHold: since 2026-11-20 Nordea lists a card purchase that has not settled among its booked entries, as
  status BOOK dated on the day it was made, its text starting "Reservation ". The purchase arrives later as its own
  entry, so the hold taken as booked is the same purchase twice. Nordea only, and only at the start of the text: a
  settled purchase can carry the word ("Kortköp 260824 Hotel Reservation").

  `bank_name` is bank_connections.bank_name ('Nordea', 'Nordea Corporate', 'Nordea First Card')."""
  return _NORDEA.match(js_trim(bank_name or "")) is not None and js_trim_start(description).startswith("Reservation ")
