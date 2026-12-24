"""Ställda säkerheter, eventualförpliktelser and the parent company (src/lib/bokslut/arsredovisning/register-disclosures.ts):
the registers in Avtal och åtaganden write the text, the free text on arsredovisning_narratives stays a manual override. One
resolution for the PDF notes and the iXBRL filing, so the two cannot disagree: the manual text when one is written, else the
register's, else the note's "Inga."."""

from collections.abc import Mapping
from typing import Any, TypedDict

from api.common.zod import js_trim


class RegisterParentCompany(TypedDict):
  name: str
  org_number: str | None
  city: str | None


class RegisterDisclosureTexts(TypedDict):
  securities_pledged: str | None
  contingent_liabilities: str | None
  parent_company: RegisterParentCompany | None


class ManualDisclosureTexts(TypedDict):
  securities_pledged: str | None
  contingent_liabilities: str | None
  parent_company_name: str | None
  parent_company_org_number: str | None
  parent_company_city: str | None


def filled(text: str | None) -> str | None:
  return js_trim(text or "") or None


def effective_disclosure_texts(manual: Mapping[str, Any] | None, registers: RegisterDisclosureTexts | None) -> ManualDisclosureTexts:
  manual = manual or {}

  def text(key: str) -> str | None:
    written = filled(manual.get(key))
    return written if written is not None else registers[key] if registers else None  # type: ignore[literal-required]

  name = filled(manual.get("parent_company_name"))
  parent = registers["parent_company"] if registers and not name else None
  return {
    "securities_pledged": text("securities_pledged"),
    "contingent_liabilities": text("contingent_liabilities"),
    "parent_company_name": name or (parent["name"] if parent else None),
    "parent_company_org_number": manual.get("parent_company_org_number") if name else parent["org_number"] if parent else None,
    "parent_company_city": manual.get("parent_company_city") if name else parent["city"] if parent else None,
  }


def register_override_warnings(manual: Mapping[str, Any] | None, registers: RegisterDisclosureTexts | None) -> list[str]:
  """A manual text that differs from what the register says: the person should know which one the document carries."""
  if not registers:
    return []
  manual = manual or {}
  parent = registers["parent_company"]
  checks = (
    (
      manual.get("securities_pledged"),
      registers["securities_pledged"],
      "Ställda säkerheter: den manuella texten används i stället för registret i Avtal och åtaganden. Töm fältet för att använda registret.",
    ),
    (
      manual.get("contingent_liabilities"),
      registers["contingent_liabilities"],
      "Eventualförpliktelser: den manuella texten används i stället för registret i Avtal och åtaganden. Töm fältet för att använda registret.",
    ),
    (
      manual.get("parent_company_name"),
      parent["name"] if parent else None,
      "Moderföretag: det manuellt angivna moderföretaget används i stället för koncernregistret i Avtal och åtaganden.",
    ),
  )
  return [warning for written, registered, warning in checks if filled(written) is not None and registered is not None and filled(written) != registered]
