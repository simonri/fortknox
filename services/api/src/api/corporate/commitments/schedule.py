"""What a manual agreement implies (port of src/lib/commitments/schedule.ts): its expected payments inside the same horizon the Arkiv
pipeline uses (two months back, a year ahead), so the daily observation compares them with the bank the same way, and the dates that go
to Viktiga datum (notice, end or maturity). Computed from what a person entered: amount, period, first due date (or the start) and
end. Nothing here touches the database."""

from collections.abc import Mapping
from typing import Any, Final, NamedTuple

from api.arkiv.agreements.dates import monthly_series
from api.arkiv.agreements.derive import HORIZON_FUTURE_MONTHS, HORIZON_PAST_DAYS, DeadlineDraft, ObligationDraft
from api.common.dates import add_days_iso, add_months_iso
from api.common.zod import js_trim
from api.corporate.commitments.types import INCOMING_AGREEMENT_KINDS
from api.money import round_ore

_PERIOD_MONTHS: Final = {"monthly": 1, "quarterly": 3, "yearly": 12}


class ManualSchedule(NamedTuple):
  obligations: list[ObligationDraft]
  deadlines: list[DeadlineDraft]


def _payments(terms: Mapping[str, Any], today: str) -> list[ObligationDraft]:
  anchor, period, ends_on = terms["first_due_on"] or terms["starts_on"], terms["period"], terms["ends_on"]
  amount = None if terms["amount"] is None else round_ore(terms["amount"])
  if amount is None or amount <= 0 or not period or not anchor:
    return []
  first, last = add_days_iso(today, -HORIZON_PAST_DAYS), add_months_iso(today, HORIZON_FUTURE_MONTHS)
  if period == "one_time":
    dates = [anchor] if first <= anchor <= last and (not ends_on or anchor <= ends_on) else []
  else:
    dates = monthly_series(anchor, _PERIOD_MONTHS[period], from_=first, to=last, end=ends_on)
  fields = ["amount", "period", "first_due_on" if terms["first_due_on"] else "starts_on"]
  direction = "in" if terms["kind"] in INCOMING_AGREEMENT_KINDS else "out"
  return [ObligationDraft("payment", due_on, amount, terms["currency"], estimate=False, fields=fields, direction=direction) for due_on in dates]


def _dates(terms: Mapping[str, Any]) -> list[DeadlineDraft]:
  # An ended agreement has nothing left to remember.
  ends_on = terms["ends_on"]
  if terms["status"] != "active" or not ends_on:
    return []
  title = js_trim(terms["title"])
  if terms["kind"] == "loan":
    return [DeadlineDraft("maturity", f"{title} förfaller till slutbetalning", ends_on, "important", ["ends_on"])]
  end = DeadlineDraft("end", f"{title} löper ut{', förlängs annars' if terms['renewal_terms'] else ''}", ends_on, "normal", ["ends_on"])
  if terms["notice_months"] is None:
    return [end]
  notice_on = add_months_iso(ends_on, -terms["notice_months"])
  return [DeadlineDraft("notice", f"Sista dag att säga upp: {title}", notice_on, "important", ["ends_on", "notice_months"]), end]


def manual_agreement_schedule(terms: Mapping[str, Any], today: str) -> ManualSchedule:
  """`terms`: an agreement's {kind, title, status, starts_on, ends_on, first_due_on, notice_months, renewal_terms, amount, currency,
  period}."""
  return ManualSchedule(_payments(terms, today), [d for d in _dates(terms) if d.due_on >= today])


def manual_deadline_note(title: str, draft: DeadlineDraft) -> str:
  """The note a manual agreement's date carries in Viktiga datum."""
  return f"Från avtalet {js_trim(title)} i Avtal och åtaganden. Datumet räknas fram från {', '.join(draft.fields)}."
