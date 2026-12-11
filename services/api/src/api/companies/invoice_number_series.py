"""Where a company's own invoice series stands (port of src/lib/company/invoice-number-series.ts, tenancy.api.06; the
parts the settings save reads, ported early by tenancy.delta.07).

A löpnummer has to identify the invoice uniquely within a series that lets a missing invoice be spotted (ML 17 kap
24 § p. 2, BFL 5 kap 6 §). The invoices already in the books decide where the series stands: generate_invoice_number
issues the first value from company_settings.next_invoice_number on that no invoice uses, and refuses when the series
already has a higher number, because issuing then would fill a hole in the series or restart it. The counter is the
company's choice of where its series continues, so nothing here moves it on its own.
"""

import re
from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.js_json import js_number
from api.common.zod import js_trim
from api.invoices import numbering


class InvoiceSeriesState(TypedDict):
  """Where a series stands (invoice_number_series_status)."""

  prefix: str
  next_invoice_number: int
  next_number: str | None
  highest_number: int | None
  behind: bool
  first_allowed: int


class InvoiceSeriesBehind(TypedDict):
  """The numbers a "series is behind" sentence names."""

  prefix: str
  highest_number: int
  first_allowed: int


MAX_SERIES_NUMBER = 2_147_483_646

_DIGITS = re.compile(r"^[0-9]+$")


def series_number_of(invoice_number: str | None, invoice_prefix: str | None) -> int | None:
  """The counter value an existing invoice number occupies in the company's own series, or None when it is not in that
  series. generate_invoice_number writes invoice_prefix followed by digits, so with a prefix only `<prefix><digits>` is
  in the series; without one, only bare digits. Anything else (a credit-note prefix, a year-dashed number, letters
  inside, bare digits under a prefixed series) is another series."""
  raw = js_trim(invoice_number) if invoice_number is not None else ""
  if not raw:
    return None
  prefix = invoice_prefix or ""
  if prefix and not raw.startswith(prefix):
    return None
  digits = raw[len(prefix) :]
  if not _DIGITS.match(digits):
    return None
  n = int(digits)
  return n if 0 < n <= MAX_SERIES_NUMBER else None


def format_series_number(prefix: str, value: int) -> str:
  """A series value as generate_invoice_number prints it: the prefix, then at least three digits."""
  return f"{prefix}{js_number(value).rjust(3, '0')}"


async def read_invoice_series(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  document_type: Literal["invoice", "proforma"] = "invoice",
  prefix: str | None = None,
  next_number: int | None = None,
) -> InvoiceSeriesState | None:
  """Read where the company's series stands, or judge a proposed prefix and next number (the settings check). None
  when the company has no settings row. Raises the database error when the read fails, so a check fails closed."""
  data: Any = await numbering.invoice_number_series_status(session, company_id, document_type, prefix, next_number)
  return data or None


def invoice_series_behind_messages(series: InvoiceSeriesBehind) -> dict[str, str]:
  """Why a number cannot be issued or chosen under the series' highest number, and what the company does about it.
  One wording for issuing and for the settings check, in both languages."""
  highest = format_series_number(series["prefix"], series["highest_number"])
  first_allowed = js_number(series["first_allowed"])
  return {
    "sv": (
      f"Det finns redan fakturor med nummer upp till {highest} i nummerserien. "
      + f"Ställ in Nästa fakturanummer på {first_allowed} eller högre under Inställningar > Fakturor, "
      + "eller lägg till ett prefix för en ny nummerserie."
    ),
    "en": (
      f"The invoice series already has numbers up to {highest}. "
      + f"Set next_invoice_number to {first_allowed} or higher, or a new invoice_prefix for a new series."
    ),
  }
