# ruff: noqa: E501 (the SQL is kept as Accounted wrote it)
"""The read-only draws behind the parties shadow evaluations (ports of scripts/parties/draw-golden-set.sql and
draw-selection-gold.sql; the commands are `api.cli parties draw-golden-set` and `draw-selection-gold`).

The OUTPUT contains customer voucher text, which can include person names (salary vouchers, expense claims). Write it
to dev_docs/parties/golden/ (gitignored) and label it there; never commit it. Only aggregate results and the labelling
vocabulary (docs/parties/resolver-phase0.md) belong in the repository.

Accounted's SQL called public.normalize_counterparty_key(), which Fortknox has no SQL copy of (a python_service
helper). The draws keep the SQL as it was and key the descriptions with the Python mirror instead
(api.bookkeeping.counterparty_templates.normalize_counterparty_name, what the resolver keys with): every posted
voucher description goes into a temporary table, and a temporary pg_temp.normalize_counterparty_key() looks the key
up there ('' for NULL, as the SQL function returned). The transaction is rolled back, so nothing persists.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.common.js_json import json_parse

# 1. Keys for the pre-classifier (draw-golden-set.sql, first statement).
GOLDEN_KEYS_SQL = r"""
-- Parties, phase 0: draw the golden set for the counterparty resolver.
--
-- Read-only. Run against prod through the Supabase MCP (execute_sql) or psql.
-- The OUTPUT contains customer voucher text, which can include person names
-- (salary vouchers, expense claims). It must never be committed to this
-- public repository: write it to dev_docs/parties/golden/ (gitignored) and
-- label it there. Only aggregate results and the labelling vocabulary belong
-- in the repo.
--
-- Scope: posted SIE-imported vouchers (source_type = 'import') with at least
-- one expense debit line (4xxx-7xxx), sandbox tenants excluded. Keys are the
-- shipped normalize_counterparty_key() so the sample matches what the
-- resolver will see. Three strata so the set is not dominated by one tenant:
--   fleet  = key seen in 5+ companies (60 rows)
--   heavy  = 20+ vouchers in fewer companies (60 rows)
--   tail   = everything else with 3+ vouchers (80 rows)
-- Ordering by md5(key) makes the draw deterministic and re-runnable.

-- 1. Keys for the pre-classifier (party / category / payroll / adjustment /
--    authority / bank / intermediary / unsure).
WITH real_co AS (SELECT id FROM companies WHERE name NOT ILIKE '%sandl%'),
scope AS (
  SELECT je.id, je.company_id, je.description, pg_temp.normalize_counterparty_key(je.description) AS k,
         (SELECT l.account_number FROM journal_entry_lines l
           WHERE l.journal_entry_id = je.id AND l.account_number ~ '^[4-7][0-9]{3}$'
           ORDER BY l.debit_amount DESC LIMIT 1) AS acct,
         (SELECT sum(l.debit_amount) FROM journal_entry_lines l
           WHERE l.journal_entry_id = je.id AND l.account_number ~ '^[4-7][0-9]{3}$') AS sek
  FROM journal_entries je JOIN real_co c ON c.id = je.company_id
  WHERE je.status = 'posted' AND je.source_type = 'import'
    AND EXISTS (SELECT 1 FROM journal_entry_lines l
                 WHERE l.journal_entry_id = je.id AND l.account_number ~ '^[4-7][0-9]{3}$' AND l.debit_amount > 0)
),
keys AS (
  SELECT k, count(*) AS n, count(DISTINCT company_id) AS cos,
         mode() WITHIN GROUP (ORDER BY description) AS example,
         mode() WITHIN GROUP (ORDER BY acct) AS acct, round(sum(sek)) AS sek,
         (array_agg(DISTINCT left(description, 60)))[1:3] AS variants
  FROM scope WHERE k <> '' GROUP BY k HAVING count(*) >= 3
),
strata AS (
  SELECT *,
         CASE WHEN cos >= 5 THEN 'fleet' WHEN n >= 20 THEN 'heavy' ELSE 'tail' END AS stratum,
         row_number() OVER (PARTITION BY (CASE WHEN cos >= 5 THEN 'fleet' WHEN n >= 20 THEN 'heavy' ELSE 'tail' END)
                            ORDER BY md5(k)) AS rn
  FROM keys
)
SELECT stratum, k, example, n, cos, acct, sek, variants
FROM strata
WHERE (stratum = 'fleet' AND rn <= 60) OR (stratum = 'heavy' AND rn <= 60) OR (stratum = 'tail' AND rn <= 80)
ORDER BY stratum, rn;
"""

# 2. The payee-identity base rate (draw-golden-set.sql, second statement).
BANKGIRO_BASE_RATE_SQL = r"""
-- 2. Base rate of supplier bankgiro changes in our own documents, to set the
--    severity of the payee-identity signal. "Established" = a bankgiro seen on
--    at least two documents for the same org number; a single differing value
--    is treated as OCR noise or a one-off account.
WITH real_co AS (SELECT id FROM companies WHERE name NOT ILIKE '%sandl%'),
docs AS (
  SELECT d.company_id,
         regexp_replace(coalesce(d.extracted_data->'supplier'->>'orgNumber',''), '[^0-9]', '', 'g') AS org,
         regexp_replace(coalesce(d.extracted_data->'supplier'->>'bankgiro',''), '[^0-9]', '', 'g') AS bg,
         d.created_at::date AS seen
  FROM document_attachments d JOIN real_co c ON c.id = d.company_id
  WHERE length(regexp_replace(coalesce(d.extracted_data->'supplier'->>'bankgiro',''), '[^0-9]', '', 'g')) BETWEEN 7 AND 8
    AND length(regexp_replace(coalesce(d.extracted_data->'supplier'->>'orgNumber',''), '[^0-9]', '', 'g')) = 10
),
bg_counts AS (SELECT company_id, org, bg, count(*) AS n, min(seen) AS first_seen, max(seen) AS last_seen FROM docs GROUP BY 1,2,3),
established AS (SELECT * FROM bg_counts WHERE n >= 2),
per_supplier AS (
  SELECT company_id, org, count(*) AS established_bgs, sum(n) AS docs, max(last_seen) - min(first_seen) AS span_days
  FROM established GROUP BY 1,2
)
SELECT count(*) AS suppliers_with_established_bg,
       count(*) FILTER (WHERE established_bgs >= 2) AS suppliers_with_2_established_bgs,
       round(100.0 * count(*) FILTER (WHERE established_bgs >= 2) / nullif(count(*),0), 1) AS pct,
       round(avg(span_days) FILTER (WHERE established_bgs >= 2)) AS avg_span_days_when_changed
FROM per_supplier;
"""

# draw-selection-gold.sql.
SELECTION_GOLD_SQL = r"""
-- Parties, phase 0/1: draw the document-anchored ground truth for the
-- SELECTION step. Read-only. Output contains customer voucher text: keep it
-- in dev_docs/parties/golden/, never in this public repository.
--
-- Truth without a human: a key whose voucher is linked to a document with an
-- OCR-read supplier org number is a known party; two keys in the same company
-- are the same party exactly when their org numbers agree. Keys that map to
-- several org numbers are dropped as ambiguous; documents whose "supplier"
-- org number is the company's own are dropped as the company's sales side.
WITH real_co AS (SELECT id, regexp_replace(coalesce(org_number,''), '[^0-9]', '', 'g') AS own_org FROM companies WHERE name NOT ILIKE '%sandl%'),
linked AS (
  SELECT d.company_id, je.description,
         regexp_replace(coalesce(d.extracted_data->'supplier'->>'orgNumber',''), '[^0-9]', '', 'g') AS org,
         pg_temp.normalize_counterparty_key(je.description) AS k,
         (SELECT l.account_number FROM journal_entry_lines l WHERE l.journal_entry_id = je.id AND l.account_number ~ '^[4-7][0-9]{3}$' ORDER BY l.debit_amount DESC LIMIT 1) AS acct
  FROM document_attachments d
  JOIN real_co c ON c.id = d.company_id
  JOIN journal_entries je ON je.id = d.journal_entry_id AND je.status = 'posted'
  WHERE d.extracted_data->'supplier'->>'orgNumber' IS NOT NULL
),
keys AS (
  SELECT l.company_id, l.org, l.k, count(*) AS n, mode() WITHIN GROUP (ORDER BY l.description) AS example, mode() WITHIN GROUP (ORDER BY l.acct) AS acct,
         btrim(regexp_replace(regexp_replace(l.k, '^(levfakt|levfkt|lev\.?fakt\.?|leverantörsfaktura från|leverantörsfaktura|levbet\.?|kvitto|faktura|utgift|inköp)\s+', '', 'g'), '\m\d+\M', '', 'g')) AS core
  FROM linked l JOIN real_co c ON c.id = l.company_id
  WHERE length(l.org) = 10 AND l.k <> '' AND l.org <> c.own_org
  GROUP BY l.company_id, l.org, l.k
),
uniq AS (SELECT company_id, k, min(org) AS org, sum(n) AS n, min(example) AS example, min(acct) AS acct, min(core) AS core FROM keys GROUP BY company_id, k HAVING count(DISTINCT org) = 1),
co_ok AS (SELECT company_id FROM uniq GROUP BY 1 HAVING count(DISTINCT org) >= 2 AND count(*) >= 6),
anchors AS (SELECT u.*, row_number() OVER (ORDER BY md5(u.company_id::text || u.k)) AS rn FROM uniq u JOIN co_ok USING (company_id) WHERE length(u.core) >= 4),
sample AS (SELECT * FROM anchors WHERE rn <= 320),
cands AS (
  SELECT s.rn AS anchor_rn, o.k, o.example, o.n, o.acct, o.org, extensions.similarity(s.core, o.core) AS sim,
         row_number() OVER (PARTITION BY s.rn ORDER BY extensions.similarity(s.core, o.core) DESC, o.n DESC) AS cr
  FROM sample s JOIN uniq o ON o.company_id = s.company_id AND o.k <> s.k
  WHERE extensions.similarity(s.core, o.core) >= 0.25
),
agg AS (
  SELECT s.rn, s.k AS anchor_k, s.example AS anchor_example, s.n AS anchor_n, s.acct AS anchor_acct, s.org AS anchor_org,
         (SELECT json_agg(json_build_object('k', c.k, 'example', c.example, 'n', c.n, 'acct', c.acct, 'org', c.org, 'sim', round(c.sim::numeric, 2)) ORDER BY c.sim DESC)
          FROM cands c WHERE c.anchor_rn = s.rn AND c.cr <= 6) AS candidates
  FROM sample s
)
SELECT * FROM agg WHERE candidates IS NOT NULL ORDER BY rn LIMIT 300;
"""


_KEY_TABLE = """
CREATE TEMPORARY TABLE IF NOT EXISTS counterparty_keys (description text PRIMARY KEY, k text NOT NULL)
"""

_KEY_FUNCTION = """
CREATE OR REPLACE FUNCTION pg_temp.normalize_counterparty_key(raw text) RETURNS text
LANGUAGE sql STABLE AS $$ SELECT coalesce((SELECT k FROM pg_temp.counterparty_keys WHERE description = raw), '') $$
"""


async def install_counterparty_keys(session: AsyncSession) -> int:
  """Key every posted voucher description with the Python normalizer into pg_temp.counterparty_keys and define
  pg_temp.normalize_counterparty_key() over it. Returns the number of descriptions keyed."""
  await session.execute(text(_KEY_TABLE))
  await session.execute(text("TRUNCATE pg_temp.counterparty_keys"))
  descriptions: Sequence[str] = (
    (await session.execute(text("SELECT DISTINCT description FROM journal_entries WHERE status = 'posted' AND description IS NOT NULL"))).scalars().all()
  )
  if descriptions:
    await session.execute(
      text("INSERT INTO pg_temp.counterparty_keys (description, k) VALUES (:description, :k)"),
      [{"description": d, "k": normalize_counterparty_name(d)} for d in descriptions],
    )
  await session.execute(text(_KEY_FUNCTION))
  return len(descriptions)


def _plain(value: Any) -> Any:
  """A row value as JSON: numeric as a number (integral ones as int), arrays element-wise."""
  if isinstance(value, Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  if isinstance(value, list | tuple):
    return [_plain(v) for v in value]
  return value


async def draw_golden_set(session: AsyncSession) -> tuple[list[dict[str, Any]], dict[str, Any]]:
  """The pre-classifier keys (stratum, k, example, n, cos, acct, sek, variants) and the bankgiro base-rate row."""
  await install_counterparty_keys(session)
  keys = [{k: _plain(v) for k, v in row.items()} for row in (await session.execute(text(GOLDEN_KEYS_SQL))).mappings().all()]
  base = (await session.execute(text(BANKGIRO_BASE_RATE_SQL))).mappings().one()
  return keys, {k: _plain(v) for k, v in base.items()}


async def draw_selection_gold(session: AsyncSession) -> list[dict[str, Any]]:
  """The selection anchors in the shape eval-selection reads (rn, anchor_k, anchor_example, anchor_n, anchor_acct,
  anchor_org, candidates)."""
  await install_counterparty_keys(session)
  rows = (await session.execute(text(SELECTION_GOLD_SQL))).mappings().all()
  out: list[dict[str, Any]] = []
  for row in rows:
    item = {k: _plain(v) for k, v in row.items()}
    if isinstance(item.get("candidates"), str):
      item["candidates"] = json_parse(item["candidates"])
    out.append(item)
  return out
