"""One hue per family of booking templates (port of lib/bookkeeping/template-group-colors.ts, ported early by
bookkeeping.api.07 for the proposal's hue; the web twin is apps/web/src/lib/bookkeeping/template-group-colors.ts).

The dot in front of a template and on a booked row says what kind of thing it is: families, not accounts. The hues
are decorative, and every family has a neutral fallback.
"""

from typing import Literal

type TemplateHue = Literal["green", "blue", "amber", "rose", "violet", "teal", "slate"]

_HUE_BY_GROUP: dict[str, TemplateHue] = {
  "revenue": "green",
  "it_software": "blue",
  "telecom": "blue",
  "premises": "amber",
  "equipment": "amber",
  "office_supplies": "amber",
  "vehicle": "teal",
  "travel": "teal",
  "representation": "rose",
  "marketing": "rose",
  "personnel": "violet",
  "education": "violet",
  "insurance": "slate",
  "bank_finance": "slate",
  "financial": "slate",
  "professional_services": "violet",
  "private_transfers": "slate",
  "goods": "amber",
  "tax": "slate",
  "closing": "slate",
}


def template_group_hue(group: str | None) -> TemplateHue:
  """The family's hue; slate for no group or one the map does not name."""
  return (_HUE_BY_GROUP.get(group) if group else None) or "slate"


HUE_DOT_CLASS: dict[TemplateHue, str] = {
  "green": "bg-emerald-500",
  "blue": "bg-sky-500",
  "amber": "bg-amber-500",
  "rose": "bg-rose-400",
  "violet": "bg-violet-500",
  "teal": "bg-teal-500",
  "slate": "bg-slate-400",
}
"""Tailwind background class for the dot."""

_HUE_BY_CLASS_DIGIT: dict[str, TemplateHue] = {"3": "green", "4": "amber", "5": "blue", "6": "rose", "7": "violet", "8": "teal"}


def account_hue(account: str | None) -> TemplateHue:
  """First-digit fallback for a bare account number (library templates, manual bookings)."""
  return _HUE_BY_CLASS_DIGIT.get((account or "")[:1], "slate")
