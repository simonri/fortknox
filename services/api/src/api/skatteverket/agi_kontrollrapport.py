"""Skatteverket's kontrollsvar for an AGI underlag, reduced to what a user or agent needs to fix it
(src/extensions/general/skatteverket/lib/agi-kontrollrapport.ts)."""

from collections.abc import Mapping
from typing import Any

from api.salary.personnummer import mask_personnummer_in_text

MAX_MESSAGES = 50
"""Per list: a malformed file can carry thousands."""


def _fel_list(fel: list[dict[str, Any]]) -> list[dict[str, Any]]:
  return [{"felmeddelande": mask_personnummer_in_text(f.get("felmeddelande") or ""), **({"mid": f["mid"]} if f.get("mid") else {})} for f in fel[:MAX_MESSAGES]]


def _kontrollfel(k: Mapping[str, Any]) -> dict[str, Any]:
  return {
    "felkategori": k.get("felkategori"),
    "uppgiftsTyp": k.get("uppgiftsTyp"),
    "textNyckel": k.get("textNyckel"),
    **({"specifikationsnummer": k["specifikationsnummer"]} if "specifikationsnummer" in k else {}),
    **({"identifierare": mask_personnummer_in_text(k["identifierare"])} if k.get("identifierare") else {}),
    "felmeddelande": mask_personnummer_in_text(k.get("felmeddelande") or ""),
    "felstatus": k.get("felstatus"),
  }


def summarize_agi_kontrollrapport(kontroll: Mapping[str, Any]) -> dict[str, Any] | None:
  """The overall status, the counts and every felmeddelande, each personnummer masked; the employer id is dropped. `truncated`
  when a list was cut. None when Skatteverket sent no kontrollrapport."""
  rapport = kontroll.get("kontrollrapport")
  if not rapport:
    return None
  valideringsfel, bearbetningsfel = rapport.get("valideringsfel") or [], rapport.get("bearbetningsfel") or []
  perioder = [p for ag in rapport.get("redovisningsperioder") or [] for p in ag.get("perioder") or []]
  lists = [valideringsfel, bearbetningsfel, *(p.get("kontrollfel") or [] for p in perioder)]
  return {
    "kontrollresultat_status": kontroll.get("status"),
    "status": rapport.get("status"),
    "antalFel": rapport.get("antalFel"),
    "antalVarningar": rapport.get("antalVarningar"),
    "valideringsfel": _fel_list(valideringsfel),
    "bearbetningsfel": _fel_list(bearbetningsfel),
    "redovisningsperioder": [
      {
        "period": p.get("period"),
        "antalFel": p.get("antalFel"),
        "antalVarningar": p.get("antalVarningar"),
        "kontrollfel": [_kontrollfel(k) for k in (p.get("kontrollfel") or [])[:MAX_MESSAGES]],
      }
      for p in perioder
    ],
    "truncated": any(len(fel) > MAX_MESSAGES for fel in lists),
  }


def first_agi_kontroll_message(summary: Mapping[str, Any] | None) -> str | None:
  """The first error message, for a one-line refusal."""
  if not summary:
    return None
  kontrollfel = [k for p in summary["redovisningsperioder"] for k in p["kontrollfel"]]
  firsts = (fel[0]["felmeddelande"] for fel in (summary["valideringsfel"], summary["bearbetningsfel"], kontrollfel) if fel)
  return next(filter(None, firsts), None)
