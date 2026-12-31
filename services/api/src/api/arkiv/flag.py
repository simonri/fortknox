"""The two gates of Arkiv (port of src/lib/arkiv/flag.ts).

The shelf is on for every company: upload, read the pages, a cheap type, the list, search, and the pages served to an
agent. It costs no model call beyond reading, it writes nothing into the company, and it has no flag.

The brain rolls out per company: extraction, facts, agreements with their obligations, findings, questions, the graph.
ARKIV_BRAIN_COMPANY_IDS lists the companies (comma-separated ids, or `*` for everyone); unset means nobody, so a
deploy never starts extracting every archive at once.

The section in the app (the Dokument entry in the sidebar and its pages) shows only for the companies in
ARKIV_COMPANY_IDS (ids, or `*`); unset means nobody sees it. The shelf keeps working underneath for everyone, and
nothing leaves Underlag for the section while it is hidden (the invoice inbox's route-from-arkiv).
"""

from typing import Any, Literal

from api.common.zod import js_trim
from api.settings import settings

type ArkivRollout = Literal["all"] | list[str]


def _rollout(value: str) -> ArkivRollout:
  raw = js_trim(value)
  if not raw:
    return []
  if raw == "*":
    return "all"
  # Each company once: the crons walk this list, and a repeated id would take a slot per repeat.
  return list(dict.fromkeys(part for part in (js_trim(s) for s in raw.split(",")) if part))


def _in_rollout(rollout: ArkivRollout, company_id: Any) -> bool:
  return bool(company_id) and (rollout == "all" or str(company_id) in rollout)


def arkiv_brain_rollout() -> ArkivRollout:
  return _rollout(settings.ARKIV_BRAIN_COMPANY_IDS)


def is_arkiv_brain_enabled(company_id: Any) -> bool:
  """The brain: only for the companies in ARKIV_BRAIN_COMPANY_IDS."""
  return _in_rollout(arkiv_brain_rollout(), company_id)


def arkiv_section_rollout() -> ArkivRollout:
  """The companies that see the Dokument section in the app."""
  return _rollout(settings.ARKIV_COMPANY_IDS)


def is_arkiv_section_enabled(company_id: Any) -> bool:
  """The section in the app: the sidebar entry, /arkiv and its pages, and the Att göra rows that lead there."""
  return _in_rollout(arkiv_section_rollout(), company_id)
