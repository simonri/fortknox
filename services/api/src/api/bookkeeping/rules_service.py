"""Regler data access (port of lib/rules/service.ts, and the parts of lib/rules/model.ts it and the routes use; ported
early by bookkeeping.api.02 for /rules). The rows are categorization_templates; the list route, the detail route and
the MCP surface read the same columns and match query.

The TS read the pre-ladder columns (is_active) when the ladder migration had not run (42703); Fortknox's schema has
the ladder columns from its baseline, so that fallback has nothing to do and is not ported.
"""

import unicodedata
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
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


async def set_rule_mode(session: AsyncSession, company_id: UUID, rule_id: str, mode: RuleMode) -> dict[str, Any] | None:
  """Change the ladder position. The BEFORE trigger on the table keeps is_active in step, so the booking engine sees
  the change immediately."""
  row = (
    (
      await session.execute(
        text(f"UPDATE categorization_templates SET mode = :m WHERE company_id = :c AND id = CAST(:id AS uuid) RETURNING {RULE_COLUMNS}"),
        {"m": mode, "c": company_id, "id": rule_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  return pg_row(row) if row is not None else None
