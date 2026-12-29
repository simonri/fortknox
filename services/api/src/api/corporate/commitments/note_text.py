"""The årsredovisning texts the registers write (port of src/lib/commitments/note-text.ts):

- Ställda säkerheter (ÅRL 5 kap. 14 §, K2 punkt 18.13-18.14): per type, företagsinteckningar, fastighetsinteckningar, tillgångar med
  äganderättsförbehåll, belånade fordringar and andra ställda säkerheter, each with the mortgage amount or the book value entered.
- Eventualförpliktelser (ÅRL 5 kap. 15 §, K2 punkt 18.15-18.19): borgensförbindelser always stated (18.16), then the others.
- What was given for group companies is stated apart (ÅRL 5 kap. 16 §).
- Koncernförhållanden: the parent's name, organisation number and säte from the parent link that holds on the balance date.

Only rows that hold on the balance date count. A category without rows answers None, so the note keeps its "Inga." and the narrative free
text (arsredovisning_narratives) still overrides whatever is generated here. The type labels are the K2 taxonomy's (se-gen-base
StalldaSakerheter*)."""

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, TypedDict

from api.annual_report.register_disclosures import RegisterDisclosureTexts, RegisterParentCompany
from api.common.format import intl_decimal
from api.common.zod import js_trim
from api.corporate.commitments.types import SecurityKind, active_on
from api.money import Number, js_math_round, round_ore, to_double

_PLEDGED_LABELS: Final[dict[SecurityKind, str]] = {
  "foretagsinteckning": "Företagsinteckningar",
  "fastighetsinteckning": "Fastighetsinteckningar",
  "aganderattsforbehall": "Tillgångar med äganderättsförbehåll",
  "belanad_fordran": "Belånade fordringar",
  "other_security": "Andra ställda säkerheter",
}
_CONTINGENCY_LABELS: Final[dict[SecurityKind, str]] = {
  "borgen": "Borgensförbindelser",
  "other_contingency": "Övriga eventualförpliktelser",
}


class SecurityNoteTexts(TypedDict):
  securities_pledged: str | None
  contingent_liabilities: str | None


def format_note_kr(amount: Number) -> str:
  """Whole kronor with Swedish digit grouping, as the other notes print amounts."""
  return intl_decimal(js_math_round(to_double(amount)), locale="sv-SE", maximum_fraction_digits=0)


def _sum(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  return round_ore(sum((Decimal(str(r["amount"])) for r in rows), Decimal(0)))


def _category_text(rows: Sequence[Mapping[str, Any]], labels: Mapping[SecurityKind, str], total_label: str) -> str | None:
  """Rows of {kind, amount, for_group_company}."""
  listed = [r for r in rows if r["kind"] in labels]
  if not listed:
    return None
  stated = [(label, of_kind) for kind, label in labels.items() if (of_kind := [r for r in listed if r["kind"] == kind])]
  sentences = [f"{label} {format_note_kr(_sum(of_kind))} kr." for label, of_kind in stated]
  if len(stated) > 1:
    sentences.append(f"{total_label} {format_note_kr(_sum(listed))} kr.")
  group = _sum(r for r in listed if r["for_group_company"])
  if group > 0:
    sentences.append(f"Varav till förmån för koncernföretag {format_note_kr(group)} kr.")
  return " ".join(sentences)


def security_note_texts(rows: Iterable[Mapping[str, Any]], balance_date: str) -> SecurityNoteTexts:
  active = [r for r in rows if active_on(r, balance_date)]
  return {
    "securities_pledged": _category_text(active, _PLEDGED_LABELS, "Summa ställda säkerheter"),
    "contingent_liabilities": _category_text(active, _CONTINGENCY_LABELS, "Summa eventualförpliktelser"),
  }


def parent_on(rows: Iterable[Mapping[str, Any]], balance_date: str) -> RegisterParentCompany | None:
  """The parent that holds on the balance date; with two, the larger holding, then the later start."""
  parents = [r for r in rows if r["relation"] == "parent" and active_on(r, balance_date)]
  if not parents:
    return None
  parent = max(parents, key=lambda r: (Decimal(str(r["ownership_percent"] or 0)), r["valid_from"] or ""))
  return {
    "name": js_trim(parent["counterparty_name"]),
    "org_number": js_trim(parent["counterparty_org_number"] or "") or None,
    "city": js_trim(parent["counterparty_registered_office"] or "") or None,
  }


def register_note_texts(securities: Iterable[Mapping[str, Any]], group_links: Iterable[Mapping[str, Any]], balance_date: str) -> RegisterDisclosureTexts:
  return {**security_note_texts(securities, balance_date), "parent_company": parent_on(group_links, balance_date)}
