"""Regler data access (port of lib/rules/service.ts, and the parts of lib/rules/model.ts it and the routes use; ported
early by bookkeeping.api.02 for /rules). The rows are categorization_templates; the list route, the detail route and
the MCP surface read the same columns and match query.

The TS read the pre-ladder columns (is_active) when the ladder migration had not run (42703); Fortknox's schema has
the ladder columns from its baseline, so that fallback has nothing to do and is not ported.
"""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.common.zod import js_trim

type RuleMode = Literal["proposed", "propose", "auto", "paused"]

# model.ts USER_SETTABLE_MODES: 'auto' is on the ladder but not settable until the autopilot tier ships.
USER_SETTABLE_MODES: tuple[RuleMode, ...] = ("propose", "paused")

RULE_COLUMNS = ", ".join(
  (
    "id",
    "counterparty_name",
    "counterparty_aliases",
    "debit_account",
    "credit_account",
    "vat_treatment",
    "vat_account",
    "category",
    "occurrence_count",
    "corrections",
    "confidence",
    "last_seen_date",
    "source",
    "mode",
    "paused_at",
    "always_review",
    "created_at",
    "updated_at",
  )
)


def _cleaned(value: str) -> str:
  """`r.replace(/[^\\p{L}\\p{N} .-]/gu, ' ').replace(/\\s+/g, ' ').trim()`"""
  kept = "".join(c if unicodedata.category(c)[0] in "LN" or c in " .-" else " " for c in value)
  return js_trim(_collapse_ws(kept))


def _collapse_ws(value: str) -> str:
  out: list[str] = []
  in_ws = False
  for c in value:
    if c.isspace() or c == "﻿":
      if not in_ws:
        out.append(" ")
      in_ws = True
    else:
      out.append(c)
      in_ws = False
  return "".join(out)


def alias_patterns(row: dict[str, Any]) -> list[str]:
  """model.ts aliasPatterns: the counterparty name and aliases as match needles, letters, digits, space, dot and
  dash only, at least 2 characters, case-insensitively unique, at most 8."""
  raw = [row["counterparty_name"], *(row.get("counterparty_aliases") or [])]
  seen: set[str] = set()
  out: list[str] = []
  for r in raw:
    cleaned = _cleaned(r)
    if len(cleaned) < 2:
      continue
    key = cleaned.lower()
    if key in seen:
      continue
    seen.add(key)
    out.append(cleaned)
    if len(out) >= 8:
      break
  return out


async def list_rules(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
  """Every rule of the company, most used first."""
  rows = await session.execute(
    text(f"SELECT {RULE_COLUMNS} FROM categorization_templates WHERE company_id = :c ORDER BY occurrence_count DESC, updated_at DESC"),
    {"c": company_id},
  )
  return [pg_row(r) for r in rows.mappings()]


async def get_rule(session: AsyncSession, company_id: UUID, rule_id: str) -> dict[str, Any] | None:
  row = (
    (
      await session.execute(
        text(f"SELECT {RULE_COLUMNS} FROM categorization_templates WHERE company_id = :c AND id = CAST(:id AS uuid)"), {"c": company_id, "id": rule_id}
      )
    )
    .mappings()
    .one_or_none()
  )
  return pg_row(row) if row is not None else None


async def list_rule_matches(
  session: AsyncSession, company_id: UUID, rule: dict[str, Any], now: datetime | None = None, limit: int = 20
) -> list[dict[str, Any]]:
  """Booked business transactions this year whose bank text matches the rule's counterparty or an alias: an
  approximation of "träffar i år" (bookings do not carry the template id, so the description is the link)."""
  patterns = alias_patterns(rule)
  if not patterns:
    return []
  year_start = f"{(now or datetime.now(UTC)).year}-01-01"
  rows = await session.execute(
    text("""
      SELECT id, date, description, amount, currency, journal_entry_id FROM transactions
       WHERE company_id = :c AND is_business = true AND date >= CAST(CAST(:ys AS text) AS date) AND description ILIKE ANY(:patterns)
       ORDER BY date DESC LIMIT :limit
    """),
    {"c": company_id, "ys": year_start, "patterns": [f"%{p}%" for p in patterns], "limit": limit},
  )
  return [pg_row(r) for r in rows.mappings()]


async def update_rule(session: AsyncSession, company_id: UUID, rule_id: str, change: Mapping[str, Any]) -> dict[str, Any] | None:
  """updateRule (ported early by bookkeeping.delta.05 for PATCH /rules/{id}): move a rule on the ladder and/or set
  whether it always asks for a review. Only the keys present in `change` (mode, always_review) are written; the BEFORE
  trigger keeps is_active in step with mode and the audit trigger logs both."""
  sets = [f"{key} = :{key}" for key in ("mode", "always_review") if key in change]
  params: dict[str, Any] = {key: change[key] for key in ("mode", "always_review") if key in change}
  row = (
    (
      await session.execute(
        text(f"UPDATE categorization_templates SET {', '.join(sets)} WHERE company_id = :c AND id = CAST(:id AS uuid) RETURNING {RULE_COLUMNS}"),
        {**params, "c": company_id, "id": rule_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  return pg_row(row) if row is not None else None


# counterpartyTemplateKey and renameCounterpartyTemplate (the pin's lib/rules/service.ts), ported ahead by
# tenancy.delta.02 for PATCH /settings/counterparty-templates (stubs/tenancy.csv): upstream moved the route's own
# rename here, its logic unchanged.

type RenameRefusal = Literal["NAME_TOO_SHORT", "NOT_FOUND", "NAME_TAKEN"]


@dataclass(frozen=True, slots=True)
class RenameOutcome:
  """{ok: true, template, changed, previousName} or {ok: false, reason}."""

  ok: bool
  template: dict[str, Any] | None = None
  changed: bool = False
  previous_name: str | None = None
  reason: RenameRefusal | None = None


def counterparty_template_key(value: str) -> str:
  """counterpartyTemplateKey: stored names are lowercase, single-spaced keys (the matcher compares them against
  normalized bank descriptions); a user-typed name gets the same shape."""
  return re.sub(r"\s+", " ", value.lower()).strip()


async def rename_counterparty_template(session: AsyncSession, company_id: UUID, template_id: str, name: str, *, dry_run: bool = False) -> RenameOutcome:
  """renameCounterpartyTemplate: rename an active counterparty template, keeping the old name as an alias so the
  matcher and the learn path keep landing on this row. A dry run reads and refuses as the rename would and answers the
  template as it would be. A failed read or write raises the database error."""
  new_name = counterparty_template_key(name)
  if len(new_name) < 2:
    return RenameOutcome(ok=False, reason="NAME_TOO_SHORT")

  async with session.begin_nested():
    current = (
      (
        await session.execute(
          text("SELECT * FROM categorization_templates WHERE id = :id AND company_id = :c AND is_active = true"), {"id": template_id, "c": company_id}
        )
      )
      .mappings()
      .one_or_none()
    )
  if current is None:
    return RenameOutcome(ok=False, reason="NOT_FOUND")
  previous_name = current["counterparty_name"]
  if previous_name == new_name:
    return RenameOutcome(ok=True, template=pg_row(current), changed=False, previous_name=previous_name)

  # (company_id, counterparty_name) is UNIQUE and includes soft-deleted rows. An active twin is a real conflict the
  # user can see and resolve; an inactive twin is invisible to them, so it is removed instead of blocking the rename.
  async with session.begin_nested():
    twins = (
      await session.execute(
        text("SELECT id, is_active FROM categorization_templates WHERE company_id = :c AND counterparty_name = :n AND id <> :id LIMIT 2"),
        {"c": company_id, "n": new_name, "id": template_id},
      )
    ).all()
  twin = twins[0] if twins else None
  if twin is not None and twin.is_active:
    return RenameOutcome(ok=False, reason="NAME_TAKEN")

  aliases = list(current["counterparty_aliases"] or [])
  if previous_name not in aliases:
    aliases.append(previous_name)

  if dry_run:
    template = {**pg_row(current), "counterparty_name": new_name, "counterparty_aliases": aliases}
    return RenameOutcome(ok=True, template=template, changed=True, previous_name=previous_name)

  if twin is not None:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM categorization_templates WHERE id = :id AND company_id = :c"), {"id": twin.id, "c": company_id})

  try:
    async with session.begin_nested():
      updated = (
        (
          await session.execute(
            text("UPDATE categorization_templates SET counterparty_name = :n, counterparty_aliases = :a WHERE id = :id AND company_id = :c RETURNING *"),
            {"n": new_name, "a": aliases, "id": template_id, "c": company_id},
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as e:
    # Lost the race against another rename or the learn path: the unique (company_id, counterparty_name) index.
    if getattr(getattr(e.orig, "__cause__", None), "sqlstate", None) == "23505":
      return RenameOutcome(ok=False, reason="NAME_TAKEN")
    raise
  return RenameOutcome(ok=True, template=pg_row(updated), changed=True, previous_name=previous_name)
