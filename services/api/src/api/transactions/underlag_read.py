"""What a person needs off an underlag to book its transaction (port of src/lib/transactions/underlag-read.ts, ported
early by banking.api.02 for GET /transactions/{id}/underlag).

Facts are read from an extraction (the inbox's, or the document's own), tolerating the shapes older extractions have.
Numbers follow JS semantics: a finite number, or a non-blank string Number() reads as finite.
"""

import math
from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from api.bookkeeping.invoice_line_vat_treatment import get_vat_treatment_for_rate
from api.bookkeeping.vat_registration import vat_treatment_for_registration
from api.common.js_json import js_to_number
from api.money import round_ore_double


class UnderlagFacts(TypedDict):
  supplier: str | None
  date: str | None
  total: float | None
  subtotal: float | None
  vat_amount: float | None
  # The one Swedish rate (25, 12 or 6) the underlag charges moms at; None when it charges none, several, or a rate
  # that is not Swedish.
  vat_rate: float | None
  currency: str | None
  kind: str | None


class UnderlagDocument(TypedDict):
  id: str
  file_name: str | None
  mime_type: str | None


class UnderlagRow(TypedDict):
  """The bank row itself, for a reader that holds only its id (the review of a samlingsverifikat, crm#1977). `text` is
  the counterparty the bank named, else the row's title."""

  date: str | None
  text: str | None
  amount: float | None
  currency: str


class TransactionUnderlag(TypedDict):
  """What GET /transactions/{id}/underlag returns: the document from either door, its facts and the row."""

  source: Literal["pinned", "matched"] | None
  document: UnderlagDocument | None
  inbox_item_id: str | None
  facts: UnderlagFacts | None
  row: UnderlagRow


# The Swedish moms rates, in the percent form the extraction writes.
SWEDISH_VAT_RATES: frozenset[float] = frozenset({25, 12, 6})

# Below this a receipt is still required by law, but asking for it before every coffee is what makes people stop
# booking. Above it the review asks the person to fetch the underlag before booking without one.
UNDERLAG_PROMPT_THRESHOLD_SEK = 500


def _num(v: Any) -> float | None:
  if isinstance(v, bool):
    return None
  if isinstance(v, int | float):
    return float(v) if math.isfinite(v) else None
  if isinstance(v, str) and v.strip() != "":
    n = js_to_number(v)
    return n if math.isfinite(n) else None
  return None


def _percent(v: Any) -> float | None:
  """A positive rate as a percent: the extraction writes 25, an older one may say 0.25."""
  n = _num(v)
  if n is None or n <= 0:
    return None
  return round_ore_double(n * 100 if n < 1 else n)


def _get(obj: Any, key: str) -> Any:
  """`obj?.key`."""
  return obj.get(key) if isinstance(obj, Mapping) else None


def _stated_vat_rate(e: Mapping[str, Any], vat_amount: float | None) -> float | None:
  """The single rate the underlag charges moms at. The VAT breakdown says it outright (its rows that carry an
  amount); without one the line rates do, but only when the document charges moms at all, so a reverse-charge
  invoice whose lines name a rate is not read as charging it."""
  breakdown = e.get("vatBreakdown") if isinstance(e.get("vatBreakdown"), list) else []
  lines = e.get("lineItems") if isinstance(e.get("lineItems"), list) else []
  charged = [row for row in breakdown if (_num(_get(row, "amount")) or 0) != 0]
  if charged:
    rates = [_percent(_get(row, "rate")) for row in charged]
  elif vat_amount is not None and vat_amount > 0:
    rates = [_percent(_get(line, "vatRate")) for line in lines]
  else:
    rates = []
  distinct = {r for r in rates if r is not None}
  if len(distinct) != 1:
    return None
  (rate,) = distinct
  return rate if rate in SWEDISH_VAT_RATES else None


def read_underlag_facts(extracted: Any) -> UnderlagFacts | None:
  if not extracted or not isinstance(extracted, Mapping):
    return None
  e = extracted
  totals = e.get("totals")
  invoice = e.get("invoice")
  vat_amount = _num(_get(totals, "vatAmount"))
  facts: UnderlagFacts = {
    "supplier": _get(e.get("supplier"), "name"),
    "date": _get(invoice, "invoiceDate"),
    "total": _num(_get(totals, "total")),
    "subtotal": _num(_get(totals, "subtotal")),
    "vat_amount": vat_amount,
    "vat_rate": _stated_vat_rate(e, vat_amount),
    "currency": _get(invoice, "currency"),
    "kind": e.get("documentKind"),
  }
  return None if all(v is None for v in facts.values()) else facts


def vat_treatment_after_account_change(
  *, account: str, current: str, underlag_rate: float | None, chosen_by_hand: bool = False, vat_registered: bool | None = None
) -> str:
  """The moms a review books after the person changes its account by hand.

  A balance-sheet (2xxx) account carries none. Otherwise the rate the underlag charges replaces the domestic
  treatment the booking carried so far, which was a default and never a reading of the document. Everything else
  keeps the carry-over: a rate the person picked by hand, a cross-border treatment (reverse charge, export), an
  underlag without one Swedish rate, and a company that is not VAT-registered."""
  if account.startswith("2"):
    return "exempt"
  if chosen_by_hand or vat_registered is False:
    return current
  if current in ("reverse_charge", "export"):
    return current
  if underlag_rate is None or underlag_rate not in SWEDISH_VAT_RATES:
    return current
  return get_vat_treatment_for_rate(underlag_rate)


def template_vat_mismatch(*, template: Mapping[str, Any] | None, underlag_rate: float | None, vat_registered: bool | None = None) -> dict[str, float] | None:
  """The two rates to name when the review's catalog template books moms at another rate than the one its underlag
  states (a massage invoice at 25 % through Friskvård, which books gym's 6 %). None unless both sides are one plain
  Swedish rate and they differ."""
  if not template or underlag_rate is None or underlag_rate not in SWEDISH_VAT_RATES:
    return None
  if template.get("default_private") or template.get("deductibility") == "non_deductible":
    return None
  treatment = vat_treatment_for_registration(template.get("vat_treatment"), vat_registered)
  # [...SWEDISH_VAT_RATES] iterates in insertion order: 25, 12, 6.
  template_rate = next((rate for rate in (25, 12, 6) if get_vat_treatment_for_rate(rate) == treatment), None)
  if template_rate is None or template_rate == underlag_rate:
    return None
  return {"underlag": underlag_rate, "template": template_rate}


def needs_underlag_prompt(amount_sek: float | None) -> bool:
  return amount_sek is not None and math.isfinite(amount_sek) and abs(amount_sek) >= UNDERLAG_PROMPT_THRESHOLD_SEK


def vat_disagrees(document_vat: float | None, proposed_vat: float | None, tolerance_sek: float = 1) -> bool:
  """The document's moms and the proposed moms disagree by more than rounding."""
  if document_vat is None or proposed_vat is None:
    return False
  return abs(document_vat - proposed_vat) > tolerance_sek
