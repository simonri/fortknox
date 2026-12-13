"""Ports of the dimension report RPCs (db_objects: ledger, python_service), read by lib/reports/dimension-pnl.ts and
lib/reports/dimension-cross.ts (reports.api.04, reports.api.12) and the gnubok_get_dimension_pnl MCP tool:

- get_dimension_pnl_buckets (migration 20261023093900_ledger_account_days), with its helper
  ledger_period_dimension_days (20261024140100) inlined;
- get_dimension_cross_buckets and get_dimension_cross_lines (20261101121500_dimension_cross_report), with the helpers
  ledger_tagset_days_ready, ledger_account_days_ready, dimension_code_trim and dimension_tag_code inlined (their
  db_objects rows are python_service helpers carried by these ports).

Each leaves out the same entry set as the resultatrapport: the period's opening-balance entry and closing's
year_end_chain_entry_ids (the year-end chain), read once per call.

Tenancy: the SQL functions were SECURITY INVOKER, so RLS gave a signed-in non-member no fiscal period, no entries, no
summary rows (an empty result, never an error). As api.bookkeeping.trial_balance_aggregates does, every read here
carries `app.current_user_id() IS NULL OR public.caller_is_company_member(company)`; the trusted server path (no user)
reads every company.

Sums are numeric (Decimal), never float; codes are returned as stored (the reports trim and merge them).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.closing import service as closing

_TENANT_GUARD = "(app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)))"

# dimension_code_trim: the characters JavaScript's String.prototype.trim removes, NULL when nothing is left.
_JS_WS = r"[\t\n\v\f\r    -     　﻿]"
_TRIM_PATTERN = f"^{_JS_WS}+|{_JS_WS}+$"


def _code_trim(expr: str) -> str:
  return f"nullif(regexp_replace({expr}, :trim_pattern, '', 'g'), '')"


def _tag_code(dimensions: str, dim_no: str) -> str:
  """dimension_tag_code: a line's string value on one dimension, trimmed; NULL without a string tag or only blanks."""
  return f"(CASE WHEN jsonb_typeof({dimensions} -> {dim_no}) = 'string' THEN {_code_trim(f'{dimensions} ->> {dim_no}')} END)"


_EXCLUDE = bindparam("exclude_ids", type_=ARRAY(PgUUID(as_uuid=True)))

_OPENING_BALANCE_ENTRY = text(f"""
  SELECT fp.opening_balance_entry_id
  FROM public.fiscal_periods fp
  WHERE fp.id = CAST(:fiscal_period_id AS uuid)
    AND fp.company_id = CAST(:company_id AS uuid)
    AND {_TENANT_GUARD}
""")

_ACCOUNT_DAYS_READY = f"""
  SELECT EXISTS (SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid))
     AND {_TENANT_GUARD}
"""

_TAGSET_DAYS_READY = f"""
  SELECT EXISTS (SELECT 1 FROM public.ledger_tagset_days_companies r WHERE r.company_id = CAST(:company_id AS uuid))
     AND {_TENANT_GUARD}
"""


async def _exclude_ids(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID) -> list[UUID] | None:
  """`coalesce(array_remove(ARRAY[fp.opening_balance_entry_id], NULL), '{}') || year_end_chain_entry_ids(...)` read
  FROM the period: None (SQL NULL) when the caller sees no such period of the company."""
  period = (await session.execute(_OPENING_BALANCE_ENTRY, {"company_id": str(company_id), "fiscal_period_id": str(fiscal_period_id)})).one_or_none()
  if period is None:
    return None
  ids = [period.opening_balance_entry_id] if period.opening_balance_entry_id is not None else []
  ids += list(await closing.year_end_chain_entry_ids(session, company_id, fiscal_period_id))
  return [UUID(str(i)) for i in ids]


async def _flag(session: AsyncSession, sql: str, company_id: UUID) -> bool:
  return bool((await session.execute(text(sql), {"company_id": str(company_id)})).scalar_one())


def _bucket(row: Any, *codes: str) -> dict[str, Any]:
  out: dict[str, Any] = {"account_number": row.account_number}
  for code in codes:
    out[code] = getattr(row, code)
  out["debit"] = Decimal(row.debit)
  out["credit"] = Decimal(row.credit)
  return out


_PNL_FROM_DAYS = text(f"""
  SELECT t.account_number, t.code, t.debit, t.credit
  FROM (
    SELECT d.account_number, d.code, sum(d.debit) AS debit, sum(d.credit) AS credit
    FROM (
      -- ledger_period_dimension_days(p_company_id, p_fiscal_period_id, p_dim_no, NULL, v_exclude_ids)
      SELECT x.code, x.account_number, x.entry_date, x.debit, x.credit, x.line_count
      FROM public.ledger_dimension_days x
      WHERE x.company_id = CAST(:company_id AS uuid)
        AND x.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
        AND x.dim_no = :dim_no
        AND {_TENANT_GUARD}
      UNION ALL
      SELECT l.dimensions ->> :dim_no, l.account_number, e.entry_date,
             -coalesce(l.debit_amount, 0), -coalesce(l.credit_amount, 0), -1
      FROM (SELECT DISTINCT u.id FROM unnest(coalesce(:exclude_ids, CAST('{{}}' AS uuid[]))) AS u(id)) AS ex
      JOIN public.journal_entries e ON e.id = ex.id
      JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
      WHERE e.company_id = CAST(:company_id AS uuid)
        AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
        AND e.status IN ('posted', 'reversed')
        AND jsonb_typeof(l.dimensions -> :dim_no) = 'string'
        AND {_TENANT_GUARD}
    ) d
    WHERE (CAST(:from_date AS date) IS NULL OR d.entry_date >= CAST(:from_date AS date))
      AND (CAST(:to_date AS date) IS NULL OR d.entry_date <= CAST(:to_date AS date))
    GROUP BY 1, 2
    HAVING sum(d.line_count) > 0
  ) t
  ORDER BY t.account_number, t.code
""").bindparams(_EXCLUDE)

_PNL_FROM_LINES = text(f"""
  SELECT t.account_number, t.code, t.debit, t.credit
  FROM (
    SELECT l.account_number, l.dimensions ->> :dim_no AS code,
           sum(coalesce(l.debit_amount, 0)) AS debit, sum(coalesce(l.credit_amount, 0)) AS credit
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND {_TENANT_GUARD}
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
      AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
      AND e.id <> ALL (coalesce(:exclude_ids, CAST('{{}}' AS uuid[])))
      AND jsonb_typeof(l.dimensions -> :dim_no) = 'string'
    GROUP BY 1, 2
  ) t
  ORDER BY t.account_number, t.code
""").bindparams(_EXCLUDE)


async def get_dimension_pnl_buckets(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, dim_no: str, from_date: date | None, to_date: date | None
) -> list[dict[str, Any]]:
  """The posted lines of the period tagged on one dimension, summed per account and code: [{account_number, code,
  debit, credit}], the IB entry and the year-end chain left out. From ledger_dimension_days once the company is built,
  from the lines otherwise."""
  exclude_ids = await _exclude_ids(session, company_id, fiscal_period_id)
  params = {
    "company_id": str(company_id),
    "fiscal_period_id": str(fiscal_period_id),
    "dim_no": dim_no,
    "from_date": from_date,
    "to_date": to_date,
    "exclude_ids": exclude_ids,
  }
  query = _PNL_FROM_DAYS if await _flag(session, _ACCOUNT_DAYS_READY, company_id) else _PNL_FROM_LINES
  return [_bucket(row, "code") for row in await session.execute(query, params)]


_CODE_A = "CASE WHEN jsonb_typeof(l.dimensions -> :dim_a) = 'string' THEN l.dimensions ->> :dim_a END"
_CODE_B = "CASE WHEN jsonb_typeof(l.dimensions -> :dim_b) = 'string' THEN l.dimensions ->> :dim_b END"
_TAGGED_ON_EITHER = "(jsonb_typeof(l.dimensions -> :dim_a) = 'string' OR jsonb_typeof(l.dimensions -> :dim_b) = 'string')"
_CROSS_ORDER = "ORDER BY t.account_number, t.code_a, t.code_b"

_CROSS_FROM_TAGSETS = text(f"""
  SELECT t.account_number, t.code_a, t.code_b, t.debit, t.credit
  FROM (
    SELECT s.account_number, s.code_a, s.code_b, sum(s.debit) AS debit, sum(s.credit) AS credit
    FROM (
      SELECT d.account_number, d.tags ->> :dim_a AS code_a, d.tags ->> :dim_b AS code_b,
             d.debit, d.credit, d.line_count
      FROM public.ledger_tagset_days d
      WHERE d.company_id = CAST(:company_id AS uuid)
        AND {_TENANT_GUARD}
        AND d.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
        AND d.account_number >= '3000' AND d.account_number < '9000'
        AND (CAST(:from_date AS date) IS NULL OR d.entry_date >= CAST(:from_date AS date))
        AND (CAST(:to_date AS date) IS NULL OR d.entry_date <= CAST(:to_date AS date))
        AND (d.tags ? :dim_a OR d.tags ? :dim_b)
      UNION ALL
      -- The left-out entries' lines, negated (they are in the stored rows).
      SELECT l.account_number, {_CODE_A}, {_CODE_B},
             -coalesce(l.debit_amount, 0), -coalesce(l.credit_amount, 0), -1
      FROM (SELECT DISTINCT u.id FROM unnest(:exclude_ids) AS u(id)) ex
      JOIN public.journal_entries e ON e.id = ex.id
      JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
      WHERE e.company_id = CAST(:company_id AS uuid)
        AND {_TENANT_GUARD}
        AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
        AND e.status IN ('posted', 'reversed')
        AND (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
        AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
        AND l.account_number >= '3000' AND l.account_number < '9000'
        AND {_TAGGED_ON_EITHER}
    ) s
    GROUP BY 1, 2, 3
    HAVING sum(s.line_count) > 0
  ) t
  {_CROSS_ORDER}
""").bindparams(_EXCLUDE)

_CROSS_FROM_LOCATOR = text(f"""
  SELECT t.account_number, t.code_a, t.code_b, t.debit, t.credit
  FROM (
    SELECT l.account_number, {_CODE_A} AS code_a, {_CODE_B} AS code_b,
           sum(coalesce(l.debit_amount, 0)) AS debit, sum(coalesce(l.credit_amount, 0)) AS credit
    FROM (
      -- The verifikat with a line tagged on either dimension.
      SELECT DISTINCT d.journal_entry_id
      FROM public.ledger_dimension_entries d
      WHERE d.company_id = CAST(:company_id AS uuid)
        AND {_TENANT_GUARD}
        AND d.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
        AND d.dim_no IN (:dim_a, :dim_b)
        AND d.account_number >= '3000' AND d.account_number < '9000'
        AND (CAST(:from_date AS date) IS NULL OR d.entry_date >= CAST(:from_date AS date))
        AND (CAST(:to_date AS date) IS NULL OR d.entry_date <= CAST(:to_date AS date))
    ) x
    JOIN public.journal_entries e ON e.id = x.journal_entry_id
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND e.id <> ALL (:exclude_ids)
      AND l.account_number >= '3000' AND l.account_number < '9000'
      AND {_TAGGED_ON_EITHER}
    GROUP BY 1, 2, 3
  ) t
  {_CROSS_ORDER}
""").bindparams(_EXCLUDE)

_CROSS_FROM_LINES = text(f"""
  SELECT t.account_number, t.code_a, t.code_b, t.debit, t.credit
  FROM (
    SELECT l.account_number, {_CODE_A} AS code_a, {_CODE_B} AS code_b,
           sum(coalesce(l.debit_amount, 0)) AS debit, sum(coalesce(l.credit_amount, 0)) AS credit
    FROM public.journal_entries e
    JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE e.company_id = CAST(:company_id AS uuid)
      AND {_TENANT_GUARD}
      AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
      AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
      AND e.id <> ALL (:exclude_ids)
      AND l.account_number >= '3000' AND l.account_number < '9000'
      AND {_TAGGED_ON_EITHER}
    GROUP BY 1, 2, 3
  ) t
  {_CROSS_ORDER}
""").bindparams(_EXCLUDE)


def _two_dimensions(rpc: str, dim_a: str | None, dim_b: str | None) -> None:
  if dim_a is None or dim_b is None or dim_a == dim_b:
    raise RpcError(f"{rpc}: two different dimensions are required", "22023")


async def get_dimension_cross_buckets(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, dim_a: str, dim_b: str, from_date: date | None, to_date: date | None
) -> list[dict[str, Any]]:
  """The posted result lines (3000-8999) of the period tagged on either dimension, summed per account and the two raw
  codes: [{account_number, code_a, code_b, debit, credit}]. The IB entry and the year-end chain are left out. Read
  from ledger_tagset_days once the company is built, else from the ledger_dimension_entries locator, else from the
  lines. Refuses one dimension on both axes (RpcError 22023)."""
  _two_dimensions("get_dimension_cross_buckets", dim_a, dim_b)
  exclude_ids = await _exclude_ids(session, company_id, fiscal_period_id) or []
  params = {
    "company_id": str(company_id),
    "fiscal_period_id": str(fiscal_period_id),
    "dim_a": dim_a,
    "dim_b": dim_b,
    "from_date": from_date,
    "to_date": to_date,
    "exclude_ids": exclude_ids,
  }
  if await _flag(session, _TAGSET_DAYS_READY, company_id):
    query = _CROSS_FROM_TAGSETS
  elif await _flag(session, _ACCOUNT_DAYS_READY, company_id):
    query = _CROSS_FROM_LOCATOR
  else:
    query = _CROSS_FROM_LINES
  return [_bucket(row, "code_a", "code_b") for row in await session.execute(query, params)]


_CROSS_LINES = text(f"""
  SELECT l.id AS line_id, e.id AS journal_entry_id, e.entry_date, e.voucher_series, e.voucher_number, e.description,
         l.line_description, l.account_number, l.debit_amount, l.credit_amount, l.dimensions
  FROM public.journal_entries e
  JOIN public.journal_entry_lines l ON l.journal_entry_id = e.id
  WHERE e.company_id = CAST(:company_id AS uuid)
    AND {_TENANT_GUARD}
    AND e.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
    AND e.status IN ('posted', 'reversed')
    AND (CAST(:from_date AS date) IS NULL OR e.entry_date >= CAST(:from_date AS date))
    AND (CAST(:to_date AS date) IS NULL OR e.entry_date <= CAST(:to_date AS date))
    AND e.id <> ALL (:exclude_ids)
    AND l.account_number >= :account_from
    AND CASE WHEN CAST(:account_to AS text) IS NULL THEN l.account_number < '9000'
             ELSE l.account_number <= CAST(:account_to AS text) AND l.account_number < '9000' END
    -- NULL-safe: a line without the key reads NULL, the untagged code.
    AND {_tag_code("l.dimensions", ":dim_a")} IS NOT DISTINCT FROM CAST(:code_a AS text)
    AND {_tag_code("l.dimensions", ":dim_b")} IS NOT DISTINCT FROM CAST(:code_b AS text)
    AND (CAST(:after_date AS date) IS NULL
         OR (e.entry_date, e.voucher_number, l.id)
            > (CAST(:after_date AS date), CAST(:after_voucher AS integer), CAST(:after_line_id AS uuid)))
    AND (CAST(:walk_dim AS text) IS NULL OR e.id IN (
          SELECT d.journal_entry_id
          FROM public.ledger_dimension_entries d
          WHERE d.company_id = CAST(:company_id AS uuid)
            AND d.fiscal_period_id = CAST(:fiscal_period_id AS uuid)
            AND d.dim_no = CAST(:walk_dim AS text)
            AND {_code_trim("d.code")} = CAST(:walk_code AS text)
            AND d.account_number >= :account_from
            AND d.account_number < '9000'
            AND (CAST(:from_date AS date) IS NULL OR d.entry_date >= CAST(:from_date AS date))
            AND (CAST(:to_date AS date) IS NULL OR d.entry_date <= CAST(:to_date AS date))))
  ORDER BY e.entry_date, e.voucher_number, l.id
  LIMIT :fetch
""").bindparams(_EXCLUDE)

_TRIM = text("SELECT nullif(regexp_replace(CAST(:code AS text), :trim_pattern, '', 'g'), '')")


async def _code_trim_of(session: AsyncSession, code: str | None) -> str | None:
  """public.dimension_code_trim(p_code), evaluated by the database's regex as the SQL function was."""
  if code is None:
    return None
  return (await session.execute(_TRIM, {"code": code, "trim_pattern": _TRIM_PATTERN})).scalar_one()


async def get_dimension_cross_lines(
  session: AsyncSession,
  company_id: UUID,
  fiscal_period_id: UUID,
  dim_a: str,
  code_a: str | None,
  dim_b: str,
  code_b: str | None,
  account_from: str | None,
  account_to: str | None,
  from_date: date | None,
  to_date: date | None,
  after_date: date | None,
  after_voucher: int | None,
  after_line_id: UUID | None,
  limit: int | None,
) -> dict[str, Any]:
  """One page of the lines behind a cell of the cross report, in (entry_date, voucher_number, line_id) order after
  the keyset: {lines: [{line_id, journal_entry_id, entry_date, voucher_series, voucher_number, description,
  line_description, account_number, debit_amount, credit_amount, dimensions}], has_more}. Codes compare trimmed as
  JavaScript trims; NULL is the untagged row or column. At most `limit` lines (default 200, clamped to 1..1000)."""
  v_code_a = await _code_trim_of(session, code_a)
  v_code_b = await _code_trim_of(session, code_b)
  v_limit = min(max(limit if limit is not None else 200, 1), 1000)
  v_from = max(account_from if account_from is not None else "3000", "3000")
  _two_dimensions("get_dimension_cross_lines", dim_a, dim_b)
  exclude_ids = await _exclude_ids(session, company_id, fiscal_period_id) or []

  # A value narrows the read to the verifikat tagged with it.
  walk_dim: str | None = None
  walk_code: str | None = None
  if await _flag(session, _ACCOUNT_DAYS_READY, company_id):
    if v_code_a is not None:
      walk_dim, walk_code = dim_a, v_code_a
    elif v_code_b is not None:
      walk_dim, walk_code = dim_b, v_code_b

  rows = (
    await session.execute(
      _CROSS_LINES,
      {
        "company_id": str(company_id),
        "fiscal_period_id": str(fiscal_period_id),
        "dim_a": dim_a,
        "dim_b": dim_b,
        "code_a": v_code_a,
        "code_b": v_code_b,
        "account_from": v_from,
        "account_to": account_to,
        "from_date": from_date,
        "to_date": to_date,
        "after_date": after_date,
        "after_voucher": after_voucher,
        "after_line_id": str(after_line_id) if after_line_id is not None else None,
        "walk_dim": walk_dim,
        "walk_code": walk_code,
        "exclude_ids": exclude_ids,
        "trim_pattern": _TRIM_PATTERN,
        "fetch": v_limit + 1,
      },
    )
  ).mappings()
  lines = [
    {
      "line_id": str(row["line_id"]),
      "journal_entry_id": str(row["journal_entry_id"]),
      "entry_date": row["entry_date"].isoformat(),
      "voucher_series": row["voucher_series"],
      "voucher_number": row["voucher_number"],
      "description": row["description"],
      "line_description": row["line_description"],
      "account_number": row["account_number"],
      "debit_amount": row["debit_amount"],
      "credit_amount": row["credit_amount"],
      "dimensions": row["dimensions"],
    }
    for row in rows
  ]
  return {"lines": lines[:v_limit], "has_more": len(lines) > v_limit}
