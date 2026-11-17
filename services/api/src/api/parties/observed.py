"""Observed parties: counterparts derived from posted vouchers, never stored (port of src/lib/parties/observed.ts and of
the get_observed_parties RPC, ported early by parties.api.01).

The RPC was SQL keyed on public.ledger_key(description). Fortknox has no SQL ledger_key (it was a helper of this
python_service RPC), so the distinct eligible descriptions are read first, keyed in Python with
api.parties.ledger_key.ledger_key (the TS mirror Accounted pinned to the SQL), and the mapping is handed back to the
original statement: mode(), percentile_cont, array_agg(DISTINCT …)[1:8], the collation-ordered ties and the round()s
stay Postgres'. Each row is classified by the deterministic pre-classifier so callers can route it.

An observed party is the RPC's JSON object (snake_case keys) plus `label` and `rhythm`.
"""

import json
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import current_db_context
from api.parties.classify import PartyLabel, classify_key
from api.parties.ledger_key import ledger_key
from api.parties.rpc import RpcError, as_rpc

type Rhythm = Literal["weekly", "monthly", "quarterly", "yearly", "irregular"] | None
type ObservedParty = dict[str, Any]

_ENTRIES_AND_MONEY = """
  entries AS MATERIALIZED (
    SELECT je.id, je.entry_date, je.description
    FROM journal_entries je
    WHERE je.company_id = CAST(:c AS uuid)
      AND je.status = 'posted'
      AND je.source_type NOT IN ('storno', 'opening_balance', 'year_end', 'vat_settlement')
      AND (CAST(CAST(:from_date AS text) AS date) IS NULL OR je.entry_date >= CAST(CAST(:from_date AS text) AS date))
      AND je.description IS NOT NULL
      AND btrim(je.description) <> ''
      AND NOT EXISTS (
        SELECT 1 FROM transactions t
        WHERE t.journal_entry_id = je.id
          AND t.merchant_name IS NOT NULL
          AND btrim(t.merchant_name) <> ''
      )
  ),
  money AS MATERIALIZED (
    SELECT e.id, e.entry_date, e.description,
           array_agg(l.account_number) FILTER (WHERE l.account_number ~ '^[3-8][0-9]{3}$') AS result_accounts,
           coalesce(sum(l.debit_amount) FILTER (WHERE l.account_number ~ '^[4-7][0-9]{3}$'), 0) AS expense_sek,
           coalesce(sum(l.credit_amount) FILTER (WHERE l.account_number ~ '^3[0-9]{3}$'), 0) AS revenue_sek
    FROM entries e
    JOIN journal_entry_lines l ON l.journal_entry_id = e.id
    WHERE l.account_number >= '3000' AND l.account_number < '9000'
    GROUP BY e.id, e.entry_date, e.description
    HAVING coalesce(sum(l.debit_amount) FILTER (WHERE l.account_number ~ '^[4-7][0-9]{3}$'), 0) > 0
        OR coalesce(sum(l.credit_amount) FILTER (WHERE l.account_number ~ '^3[0-9]{3}$'), 0) > 0
  )
"""

_DESCRIPTIONS = f"WITH {_ENTRIES_AND_MONEY} SELECT DISTINCT description FROM money"

_OBSERVED = f"""
  WITH {_ENTRIES_AND_MONEY},
  descriptions AS MATERIALIZED (
    SELECT d.description, d.k FROM unnest(CAST(:descs AS text[]), CAST(:keys AS text[])) AS d(description, k)
  ),
  keyed AS MATERIALIZED (
    SELECT m.*, d.k FROM money m JOIN descriptions d USING (description) WHERE d.k <> ''
  ),
  agg AS (
    SELECT k,
           mode() WITHIN GROUP (ORDER BY description) AS display_name,
           count(*)::bigint AS occurrences,
           count(DISTINCT description)::int AS variant_count,
           (array_agg(DISTINCT description))[1:8] AS variants,
           sum(expense_sek) AS expense_sek,
           sum(revenue_sek) AS revenue_sek,
           min(entry_date) AS first_seen,
           max(entry_date) AS last_seen
    FROM keyed
    GROUP BY k
  ),
  selected AS MATERIALIZED (
    SELECT * FROM agg ORDER BY (expense_sek + revenue_sek) DESC, occurrences DESC, display_name
    LIMIT greatest(1, least(coalesce(CAST(:lim AS integer), 200), 1000))
  ),
  selected_entries AS MATERIALIZED (
    SELECT k.* FROM keyed k JOIN selected s ON s.k = k.k
  ),
  distinct_dates AS (SELECT DISTINCT k, entry_date FROM selected_entries),
  gaps AS (
    SELECT k, (entry_date - lag(entry_date) OVER (PARTITION BY k ORDER BY entry_date)) AS gap
    FROM distinct_dates
  ),
  recur AS (
    SELECT k, round(percentile_cont(0.5) WITHIN GROUP (ORDER BY gap))::int AS cadence_days
    FROM gaps WHERE gap IS NOT NULL GROUP BY k
  ),
  acct_counts AS (
    SELECT b.k, l.account_number, count(*)::bigint AS cnt
    FROM selected_entries b
    CROSS JOIN LATERAL unnest(b.result_accounts) AS l(account_number)
    GROUP BY b.k, l.account_number
  ),
  acct_totals AS (SELECT k, sum(cnt) AS total FROM acct_counts GROUP BY k),
  dominant AS (
    SELECT DISTINCT ON (ac.k) ac.k, ac.account_number, ac.cnt, at.total
    FROM acct_counts ac JOIN acct_totals at ON at.k = ac.k
    ORDER BY ac.k, ac.cnt DESC, ac.account_number
  )
  SELECT coalesce(
    jsonb_agg(
      jsonb_build_object(
        'key', a.k,
        'name', a.display_name,
        'variants', to_jsonb(a.variants),
        'variant_count', a.variant_count,
        'occurrences', a.occurrences,
        'expense_sek', round(a.expense_sek)::bigint,
        'revenue_sek', round(a.revenue_sek)::bigint,
        'first_seen', a.first_seen,
        'last_seen', a.last_seen,
        'cadence_days', r.cadence_days,
        'dominant_account_number', d.account_number,
        'dominant_account_share',
          CASE WHEN d.total > 0 THEN round((d.cnt + 1)::numeric / (d.total + 2), 2) ELSE NULL END,
        'dominant_account_count', d.cnt,
        'dominant_account_total', d.total
      )
      ORDER BY (a.expense_sek + a.revenue_sek) DESC, a.occurrences DESC, a.display_name
    ),
    '[]'::jsonb
  )::text
  FROM selected a
  LEFT JOIN recur r ON r.k = a.k
  LEFT JOIN dominant d ON d.k = a.k
"""


@as_rpc
async def get_observed_parties_rpc(
  session: AsyncSession, company_id: UUID | str, from_date: str | None = None, limit: int | None = 200
) -> list[dict[str, Any]]:
  """The get_observed_parties RPC: observed parties from posted vouchers keyed on ledger_key(description), the
  description-keyed twin of get_ledger_deep_context for companies without bank feeds. The JSON array it returned."""
  # The RPC ran as the caller under RLS: a signed-in non-member saw no vouchers, so no rows.
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None:
    member = await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid)"), {"c": str(company_id), "u": str(ctx.user_id)}
    )
    if member.first() is None:
      return []
  params = {"c": str(company_id), "from_date": from_date}
  descriptions = [r[0] for r in (await session.execute(text(_DESCRIPTIONS), params)).all()]
  keys = [ledger_key(d) for d in descriptions]
  raw = (await session.execute(text(_OBSERVED), {**params, "descs": descriptions, "keys": keys, "lim": limit})).scalar_one()
  return json.loads(raw)


def rhythm_from_cadence(cadence_days: int | float | None) -> Rhythm:
  if cadence_days is None:
    return None
  if 5 <= cadence_days <= 9:
    return "weekly"
  if 25 <= cadence_days <= 35:
    return "monthly"
  if 80 <= cadence_days <= 100:
    return "quarterly"
  if 340 <= cadence_days <= 390:
    return "yearly"
  return "irregular"


async def get_observed_parties(
  session: AsyncSession, company_id: UUID | str, *, from_date: str | None = None, limit: int | None = None, labels: list[PartyLabel] | None = None
) -> list[ObservedParty]:
  """The RPC's rows, each classified and given its rhythm. A failed read raises `get_observed_parties failed: …` as the
  TS threw."""
  try:
    data = await get_observed_parties_rpc(session, company_id, from_date, limit if limit is not None else 200)
  except RpcError as e:
    raise RuntimeError(f"get_observed_parties failed: {e.message}") from e
  rows = data if isinstance(data, list) else []
  wanted = set(labels) if labels is not None else None
  out: list[ObservedParty] = []
  for row in rows:
    label = classify_key(row["key"], row.get("dominant_account_number"))
    if wanted is not None and label not in wanted:
      continue
    out.append({**row, "label": label, "rhythm": rhythm_from_cadence(row.get("cadence_days"))})
  return out
