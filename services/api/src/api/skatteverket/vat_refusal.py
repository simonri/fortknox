# ruff: noqa: E501 (the Swedish messages stay on one line, verbatim from the TS)
"""The one reader of a refused Momsdeklaration call (src/extensions/general/skatteverket/lib/vat-refusal.ts, crm#1866).

Skatteverket answers a refused call with its own envelope {kod, meddelandeTillAnvandare, meddelandeTillUtvecklare} (either
message can be null), the gateway's {message} when the request never reached the service, something else, or nothing. The answer
becomes Swedish sentences (what Skatteverket said, the boxes it names, what to do next) plus the same answer in fields, for the
MCP answer and the stored operation. Nothing here decides what is sent."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from api.common.js_json import json_parse
from api.salary.personnummer import mask_personnummer_in_text
from api.skatteverket.mappers import MOMSUPPGIFT_FIELD_BY_RUTA
from api.vat.moms_box_mapping import BOX_LABELS

type VatRefusalStep = Literal["validate", "draft", "draft_read", "draft_delete", "lock", "unlock"]


@dataclass(frozen=True, slots=True)
class VatRefusal:
  """`message` is for the person; `details` the same answer in fields (skv_step, skv_status, and when there: skv_kod,
  skv_user_message, skv_developer_message, skv_gateway_message, skv_rutor, skv_body)."""

  status: int
  message: str
  details: dict[str, Any]


_REFUSED: dict[VatRefusalStep, str] = {
  "validate": "Skatteverket tog inte emot deklarationen för kontroll",
  "draft": "Skatteverket tog inte emot utkastet",
  "draft_read": "Skatteverket lämnade inte ut utkastet",
  "draft_delete": "Skatteverket raderade inte utkastet",
  "lock": "Skatteverket låste inte utkastet för signering",
  "unlock": "Skatteverket låste inte upp utkastet",
}

_FILING_STEPS: frozenset[VatRefusalStep] = frozenset({"validate", "draft", "lock"})
"""The steps on the way to a filed declaration: only they are told where else it can be filed."""

_TEXT_KEYS = frozenset({"meddelandeTillAnvandare", "meddelandeTillUtvecklare", "message", "error"})

_QUOTE_MAX = 300
_BODY_MAX = 500
_KONTROLL_MAX = 5


def _is_read(key: str, value: Any) -> bool:
  """Whether a body field is one the sentence and the details already carry; anything else with a value is a shape the API
  description does not give."""
  if value is None or value == "":
    return True
  if key == "kod":
    return isinstance(value, int | float | str) and not isinstance(value, bool)
  if key == "kontrollResultat":
    return isinstance(value, dict | list)
  return key in _TEXT_KEYS and isinstance(value, str)


def _field_matcher(field: str) -> re.Pattern[str]:
  """A camelCase name is no word of any language, so it counts wherever it stands; a one-word name ("import") only as a path
  segment or a quoted property, the way the gateway writes it."""
  before = r"(?<![A-Za-z0-9])" if re.search("[A-Z]", field) else r"""(?<=[/"'.\[])"""
  return re.compile(rf"{before}{field}(?![A-Za-z0-9])")


_FIELD_MATCHERS = [(ruta.removeprefix("ruta"), _field_matcher(field)) for ruta, field in MOMSUPPGIFT_FIELD_BY_RUTA.items()]

_BOX_NUMBER_IN_TEXT = re.compile(r"(?:fält|ruta)\s+([0-9]{2})(?![0-9])", re.IGNORECASE)
_MARKUP = re.compile(r"<[a-z!/]", re.IGNORECASE)


def _cut(value: str, limit: int) -> str:
  return f"{value[:limit]}…" if len(value) > limit else value


def _said(value: Any) -> str | None:
  """A non-empty string from Skatteverket, with any personnummer in it masked."""
  value = value.strip() if isinstance(value, str) else ""
  return mask_personnummer_in_text(value) if value else None


def _as_sentence(value: str) -> str:
  return value if value.endswith((".", "!", "?")) else f"{value}."


def _list_sv(items: list[str]) -> str:
  return "".join(items) if len(items) <= 1 else f"{', '.join(items[:-1])} och {items[-1]}"


def _boxes_named_in(texts: Iterable[str | None]) -> list[dict[str, str]]:
  found: set[Any] = set()
  for said in filter(None, texts):
    found.update(box for box, pattern in _FIELD_MATCHERS if pattern.search(said))
    found.update(number for number in _BOX_NUMBER_IN_TEXT.findall(said) if number in BOX_LABELS)
  return [{"ruta": ruta, "label": BOX_LABELS[ruta]} for ruta in sorted(found)]


def kontroll_errors(kontrollresultat: Any) -> list[dict[str, Any]]:
  findings = kontrollresultat.get("resultat") if isinstance(kontrollresultat, Mapping) else None
  return [k for k in findings if isinstance(k, dict) and k.get("status") == "ERROR"] if isinstance(findings, list) else []


def describe_kontroll_errors(kontrollresultat: Any) -> str | None:
  """Skatteverket's ERROR findings as one sentence; a kod that is a box number gets our name for the box. None when there are
  none."""
  errors = kontroll_errors(kontrollresultat)
  if not errors:
    return None

  def shown(finding: dict[str, Any]) -> str:
    kod = finding["kod"].strip() if isinstance(finding.get("kod"), str) else ""
    label = BOX_LABELS.get(kod)  # type: ignore[call-overload]
    where = f"ruta {kod} ({label})" if label else kod
    return re.sub(r"[.\s]+$", "", ": ".join(filter(None, [where, _said(finding.get("beskrivning"))])))

  hidden = len(errors) - _KONTROLL_MAX
  listed = "; ".join(shown(k) for k in errors[:_KONTROLL_MAX])
  return f"Skatteverkets kontroll visade {len(errors)} fel: {listed}{f' (och {hidden} till)' if hidden > 0 else ''}."


SKV_SERVICE_FAILING_SV = "Skatteverkets tjänst har ett tekniskt fel just nu. Försök igen om en stund."
"""What a person reads when Skatteverket's own service is failing: one sentence for every declaration's door."""


def _next_step(step: VatRefusalStep, status: int) -> str:
  if status >= 500:
    return SKV_SERVICE_FAILING_SV
  if status == 409 and step in ("draft", "draft_delete"):
    return "Det finns redan ett utkast som är låst för signering hos Skatteverket. Signera det där, eller lås upp det under Fler åtgärder på momsdeklarationen och skicka igen."
  if status == 404 and step in ("validate", "draft"):
    return "Kontrollera att företagets organisationsnummer och momsperiod (månad, kvartal eller år) stämmer med det Skatteverket har registrerat."
  if step in _FILING_STEPS:
    return "Försök igen om en stund. Går det fortfarande inte kan deklarationen lämnas direkt i Skatteverkets e-tjänst."
  return "Försök igen om en stund."


def _json_object(raw: str) -> dict[str, Any] | None:
  try:
    parsed = json_parse(raw)
  except ValueError:
    return None  # A gateway's plain text or error page: read as text by the caller.
  return parsed if isinstance(parsed, dict) else None


def read_vat_refusal(response: httpx.Response, step: VatRefusalStep, *, kontrollresultat: Any = None) -> VatRefusal:
  """Read a refused answer of the Momsdeklaration API. `kontrollresultat` is the findings of the step before (the saved
  draft's, when the lock is refused): they are named when the refused answer carries none of its own."""
  status = response.status_code
  raw = response.text.strip()
  body = _json_object(raw)
  fields = body or {}

  user = _said(fields.get("meddelandeTillAnvandare"))
  developer = _said(fields.get("meddelandeTillUtvecklare"))
  gateway = _said(fields.get("message")) or _said(fields.get("error"))
  raw_kod = fields.get("kod")
  kod = raw_kod if isinstance(raw_kod, int | float) and not isinstance(raw_kod, bool) else _said(raw_kod)
  kontroll = describe_kontroll_errors(fields.get("kontrollResultat")) or describe_kontroll_errors(kontrollresultat)

  # What the body held beyond the fields read above, quoted as it came unless it is markup, which is no sentence for anyone.
  unread = raw != "" if body is None else any(not _is_read(key, value) for key, value in body.items())
  excerpt = _cut(mask_personnummer_in_text(raw), _BODY_MAX) if unread else None
  quotable = _cut(excerpt, _QUOTE_MAX) if excerpt is not None and not _MARKUP.search(excerpt) else None

  rutor = _boxes_named_in([user, developer, gateway, excerpt])

  lead = _REFUSED[step]
  if user or developer:
    sentences = [f"{lead}: {_as_sentence(user or developer or '')}"]
  elif gateway or quotable:
    sentences = [f'{lead}. Skatteverkets svar: "{gateway or quotable}".']
  elif kontroll:
    sentences = [f"{lead}."]
  else:
    sentences = [f"{lead} och angav ingen orsak (svarskod {status})."]
  if user and developer and developer != user:
    sentences.append(f"Skatteverkets detalj: {_as_sentence(developer)}")
  if kontroll:
    sentences.append(kontroll)
  if rutor:
    sentences.append(f"Det gäller {_list_sv([f'ruta {box["ruta"]} ({box["label"]})' for box in rutor])}.")
  sentences.append(_next_step(step, status))

  details: dict[str, Any] = {"skv_step": step, "skv_status": status}
  if kod is not None:
    details["skv_kod"] = kod
  for key, value in (
    ("skv_user_message", user),
    ("skv_developer_message", developer),
    ("skv_gateway_message", gateway),
    ("skv_rutor", rutor),
    ("skv_body", excerpt),
  ):
    if value:
      details[key] = value
  return VatRefusal(status, " ".join(sentences), details)
