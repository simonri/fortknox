"""Invoices whose service window crosses the year end, suggested as periodiseringar
(src/lib/bokslut/accruals/auto-detect.ts).

Suggestions under the materiality limit (materiality.py) are tagged low confidence rather than dropped: the relief is
a MAY, never a MUST, so the user can still accept them. The test is the invoice's net amount, not the computed
periodiseringsbelopp (BFN's kommentar to K2 2.4), in SEK: a foreign-currency invoice is compared through subtotal_sek,
and without a SEK amount the limit is skipped rather than compared against a number in the wrong currency. Personnel
costs (BAS 70xx-76xx) keep their confidence whatever the amount.
"""

import re
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.closing import repository
from api.closing.accruals.date_range_parser import parse_invoice_date_range
from api.closing.accruals.materiality import AccrualMateriality, accounting_framework_for_year, accrual_materiality
from api.closing.repository import AccrualCandidate
from api.common.shared_types import EntityType
from api.money import round_ore, to_double

type PeriodiseringSource = Literal["invoice", "supplier_invoice"]
type PeriodiseringConfidence = Literal["high", "medium", "low"]

_CONFIDENCE_ORDER: dict[PeriodiseringConfidence, int] = {"high": 0, "medium": 1, "low": 2}

# 78xx (avskrivningar) and 79xx (övriga rörelsekostnader) are not personnel costs.
_PERSONNEL_COST = re.compile(r"7[0-6]")


class PeriodiseringSuggestion(TypedDict):
  # invoices.id or supplier_invoices.id.
  source_invoice_id: str
  source_type: PeriodiseringSource
  # The invoice's net amount: VAT is reported in its own period and not periodised.
  original_amount: Decimal
  # The portion that falls after the period end, to reclassify to 17xx / 2970.
  periodisering_amount: Decimal
  # The parsed service window, both days included.
  parsed_start: str
  parsed_end: str
  confidence: PeriodiseringConfidence
  # One-sentence Swedish explanation for the wizard card.
  reason: str
  # Supplier or customer name and invoice number.
  source_label: str
  # 1710 for a supplier invoice, 2970 for a customer invoice.
  suggested_prepaid_account: str | None
  suggested_deferred_account: str | None


def _format_kronor(amount: Decimal) -> str:
  """Whole kronor with a space between thousands, as the wizard copy writes them ("7 000")."""
  return f"{int(amount):,}".replace(",", " ")


def _days_inclusive(start: date, end: date) -> int:
  return (end - start).days + 1


def _build_suggestion(
  row: AccrualCandidate, source_type: PeriodiseringSource, period_end: str, materiality: AccrualMateriality
) -> PeriodiseringSuggestion | None:
  """A suggestion when the parsed window extends past `period_end`: the days after it, pro rata of the window. A window
  that starts after the period end is wholly the next year's. None without a parseable window past the period end."""
  if row.subtotal <= 0:
    return None

  # The head text first, then each item: the first hit wins, and only the head text is the canonical location.
  confidence: PeriodiseringConfidence = "high"
  parsed = parse_invoice_date_range(row.notes)
  if parsed is None:
    confidence = "medium"
    parsed = next((window for text in row.item_descriptions if (window := parse_invoice_date_range(text))), None)
  if parsed is None or parsed.end_date <= period_end:
    return None

  try:
    window_start, window_end = date.fromisoformat(parsed.start_date), date.fromisoformat(parsed.end_date)
  except ValueError:
    # A window from a year before 1000 has no day count; the TS carried it on as NaN.
    return None
  total_days = _days_inclusive(window_start, window_end)
  next_year_start = max(window_start, date.fromisoformat(period_end) + timedelta(days=1))
  days_after = _days_inclusive(next_year_start, window_end)

  amount = round_ore(to_double(row.subtotal) * (days_after / total_days))
  if amount <= 0:
    return None

  is_supplier = source_type == "supplier_invoice"
  reason = (
    f"{'Leverantörsfakturan' if is_supplier else 'Kundfakturan'} löper {parsed.start_date}: {parsed.end_date}. "
    + f"{days_after} av {total_days} dagar avser nästa räkenskapsår."
  )

  if not row.currency or row.currency == "SEK":
    net_sek: Decimal | None = row.subtotal
  else:
    net_sek = row.subtotal_sek if row.subtotal_sek is not None and row.subtotal_sek > 0 else None
  limit = materiality.limit_sek
  if limit is not None and net_sek is not None and net_sek < limit and not any(_PERSONNEL_COST.match(account) for account in row.item_accounts):
    confidence = "low"
    reason = f"{reason} Under {_format_kronor(limit)} kr: behöver normalt inte periodiseras ({materiality.regelverk})."

  party = row.party_name if row.party_name is not None else ("Okänd leverantör" if is_supplier else "Okänd kund")
  return {
    "source_invoice_id": row.id,
    "source_type": source_type,
    "original_amount": row.subtotal,
    "periodisering_amount": amount,
    "parsed_start": parsed.start_date,
    "parsed_end": parsed.end_date,
    "confidence": confidence,
    "reason": reason,
    "source_label": f"{party} ({'lev.faktura' if is_supplier else 'faktura'} {row.number})" if row.number else party,
    "suggested_prepaid_account": "1710" if is_supplier else None,
    "suggested_deferred_account": None if is_supplier else "2970",
  }


def suggest_periodiseringar(
  invoices: Sequence[AccrualCandidate], supplier_invoices: Sequence[AccrualCandidate], period_end: str, materiality: AccrualMateriality
) -> list[PeriodiseringSuggestion]:
  """The suggestions of the candidate invoices, the most confident first and the biggest first among them."""
  found = [
    *(_build_suggestion(row, "invoice", period_end, materiality) for row in invoices),
    *(_build_suggestion(row, "supplier_invoice", period_end, materiality) for row in supplier_invoices),
  ]
  return sorted((s for s in found if s is not None), key=lambda s: (_CONFIDENCE_ORDER[s["confidence"]], -s["periodisering_amount"]))


async def detect_periodisering(
  session: AsyncSession, company_id: UUID, fiscal_period_id: str, *, entity_type: EntityType | None = None
) -> list[PeriodiseringSuggestion]:
  """Candidate periodiseringar for a fiscal period, from the customer and supplier invoices dated within it. Never
  posted automatically: the wizard shows them with a confidence badge and the user accepts or rejects each.

  An invoice a löpande accrual schedule already covers is handled month by month and never suggested again: that would
  periodise the same amount twice. Without `entity_type` the framework's rules decide the limit."""
  period = await repository.fiscal_period(session, company_id, fiscal_period_id)
  if period is None:
    return []

  covered_invoices, covered_supplier_invoices = await repository.invoices_with_accrual_schedule(session, company_id)
  invoices = await repository.accrual_candidate_invoices(session, company_id, period.period_start, period.period_end)
  supplier_invoices = await repository.accrual_candidate_supplier_invoices(session, company_id, period.period_start, period.period_end)
  materiality = accrual_materiality(
    entity_type,
    await accounting_framework_for_year(session, company_id, fiscal_period_id),
    period_start=period.period_start,
    period_end=period.period_end,
  )
  return suggest_periodiseringar(
    [row for row in invoices if row.id not in covered_invoices],
    [row for row in supplier_invoices if row.id not in covered_supplier_invoices],
    period.period_end,
    materiality,
  )
