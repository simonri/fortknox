"""A company's data choices (Inställningar, Datadelning och AI): port of src/lib/legal/data-choices.ts and
data-choices-store.ts. Stored as company_capability_config rows and written only by set_company_data_choice
(api.companies.data_choices), so every change has who decided, when, and a dated line in behandlingshistorik.

- ai: AI processing (categorisation, document reading and extraction, the assistant). On unless switched off. The key is
  the `ai` capability itself: switching it off is the enablement axis the paywall already reads.
- pooling: the company's anonymous patterns join the shared ones that make suggestions better for everyone (the
  counterparty directory, calibration samples). Covered by the terms: on unless the company opts out.
- contribution: real content (vouchers, documents) may be used to evaluate and improve the service. Off unless the
  company opts in. Nothing reads it yet.
"""

import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.invariants.uuid import is_uuid
from api.companies import data_choices as rpc
from api.reconciliation.db import attempt, one, rows

type DataChoice = Literal["ai", "pooling", "contribution"]
type CompanyDataChoices = dict[DataChoice, bool]

DATA_CHOICES: tuple[DataChoice, ...] = ("ai", "pooling", "contribution")
# The company_capability_config key each choice is stored under.
DATA_CHOICE_CONFIG_KEYS: dict[DataChoice, str] = {"ai": "ai", "pooling": "data:pooling", "contribution": "data:contribution"}
# What a company with no row has chosen.
DATA_CHOICE_DEFAULTS: CompanyDataChoices = {"ai": True, "pooling": True, "contribution": False}


async def read_company_data_choices(session: AsyncSession, company_id: UUID | str) -> CompanyDataChoices:
  """The company's three choices, defaults filled in. Raises on a failed read: a settings page must not show a guess."""
  if not is_uuid(str(company_id)):
    raise ValueError("readCompanyDataChoices: companyId is not a uuid")
  found, failure = await attempt(
    session,
    lambda: rows(
      session,
      "SELECT capability_key, enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key = ANY (CAST(:keys AS text[]))",
      {"c": str(company_id), "keys": list(DATA_CHOICE_CONFIG_KEYS.values())},
    ),
  )
  if failure is not None:
    raise RuntimeError(f"Failed to read data choices: {pg_error_message(failure)}") from failure
  stored = {row["capability_key"]: row["enabled"] for row in found or []}
  return {choice: stored.get(DATA_CHOICE_CONFIG_KEYS[choice], default) for choice, default in DATA_CHOICE_DEFAULTS.items()}


async def companies_with_pooling_off(session: AsyncSession, company_ids: Iterable[UUID | str]) -> set[str]:
  """Of `company_ids`, the ones whose data must not join what is shared across companies: the ones that opted out of
  pooling, and every sandbox company (company_settings.is_sandbox), whose books are seeded demo data. Every sandbox
  carries the same seeded bank texts, so counting them would promote a demo reading to the shared directory on its own
  (2026-10-26 forensic sweep). Raises on a failed read, so a caller that shares across companies can refuse to share
  instead of counting a company that said no."""
  ids = list(dict.fromkeys(str(c) for c in company_ids if is_uuid(str(c))))
  if not ids:
    return set()
  opted_out, failure = await attempt(
    session,
    lambda: rows(
      session,
      """SELECT company_id FROM company_capability_config
         WHERE capability_key = :key AND enabled = false AND company_id = ANY (CAST(:ids AS uuid[]))""",
      {"key": DATA_CHOICE_CONFIG_KEYS["pooling"], "ids": ids},
    ),
  )
  if failure is not None:
    raise RuntimeError(f"Failed to read pooling choices: {pg_error_message(failure)}") from failure
  sandboxes, failure = await attempt(
    session, lambda: rows(session, "SELECT company_id FROM company_settings WHERE is_sandbox = true AND company_id = ANY (CAST(:ids AS uuid[]))", {"ids": ids})
  )
  if failure is not None:
    raise RuntimeError(f"Failed to read sandbox companies: {pg_error_message(failure)}") from failure
  return {row["company_id"] for row in [*(opted_out or []), *(sandboxes or [])]}


async def is_pooling_on(session: AsyncSession, company_id: UUID | str) -> bool:
  """Whether one company's patterns may join the shared ones. False on a failed read."""
  try:
    return str(company_id) not in await companies_with_pooling_off(session, [company_id])
  except Exception:
    return False


# The AI switch is read on every model call (api.ai.meter), so a company's answer is kept for a short while per process.
# Switching AI off therefore takes effect within this time everywhere, and at once in the process that wrote it
# (forget_ai_switch).
AI_SWITCH_TTL_MS = 30_000
_ai_switch_cache: dict[str, tuple[bool, float]] = {}


async def is_ai_switched_off(session: AsyncSession, company_id: UUID | str, now: float | None = None) -> bool:
  """Whether the company switched AI off. Unlike the paywall (has_capability), this holds on every deployment, local
  development and self-hosted included: it is the customer's instruction, not an entitlement. A failed read answers True
  (off) and is not cached: when we cannot tell, no model sees the company's data. `now` is in milliseconds."""
  company = str(company_id)
  if not is_uuid(company):
    return False
  at = time.time() * 1000 if now is None else now
  hit = _ai_switch_cache.get(company)
  if hit is not None and at - hit[1] < AI_SWITCH_TTL_MS:
    return hit[0]
  row, failure = await attempt(
    session,
    lambda: one(
      session,
      "SELECT enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key = :key",
      {"c": company, "key": DATA_CHOICE_CONFIG_KEYS["ai"]},
    ),
  )
  if failure is not None:
    return True
  off = row is not None and row["enabled"] is False
  _ai_switch_cache[company] = (off, at)
  return off


def forget_ai_switch(company_id: UUID | str | None = None) -> None:
  """Drop a cached AI switch answer (after the company changed it, and in tests)."""
  if company_id is None:
    _ai_switch_cache.clear()
  else:
    _ai_switch_cache.pop(str(company_id), None)


@dataclass(frozen=True, slots=True)
class SetDataChoiceResult:
  """ok with unchanged/enabled, or a refusal code (DATA_CHOICE_ADMIN_REQUIRED, DATA_CHOICE_UNKNOWN)."""

  ok: bool
  unchanged: bool = False
  enabled: bool | None = None
  code: str | None = None


async def set_company_data_choice(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  choice: DataChoice,
  enabled: bool,
  decided_by: UUID | str,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> SetDataChoiceResult:
  """The one write. `decided_by` is the owner or admin deciding; the write checks the role again."""
  try:
    async with session.begin_nested():
      result: dict[str, Any] = await rpc.set_company_data_choice(
        session, company_id, DATA_CHOICE_CONFIG_KEYS[choice], enabled, decided_by, actor_type if actor_type is not None else "user", actor_label
      )
  except DBAPIError as e:
    raise RuntimeError(f"set_company_data_choice failed: {pg_error_message(e)}") from e
  if not result["ok"]:
    return SetDataChoiceResult(ok=False, code="DATA_CHOICE_UNKNOWN" if result["code"] == "DATA_CHOICE_UNKNOWN" else "DATA_CHOICE_ADMIN_REQUIRED")
  if choice == "ai":
    forget_ai_switch(company_id)
    # Once more when the write is committed: a model call in between still read, and cached, the old answer.
    event.listen(session.sync_session, "after_commit", lambda _session: forget_ai_switch(company_id), once=True)
  return SetDataChoiceResult(ok=True, unchanged=result["unchanged"] is True, enabled=enabled)
