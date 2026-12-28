"""The hard keys of the parties behind the verifikat, read from the documents linked to them (port of the get_ledger_key_evidence RPC;
called by src/lib/parties/suggest.ts).

The RPC keyed each verifikat on public.ledger_key(description). Fortknox has no SQL ledger_key, so the descriptions are keyed in
Python (api.parties.ledger_key) and handed back to the RPC's statement, as api.parties.observed does."""

import json
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db import current_db_context
from api.companies.permissions import is_company_member
from api.parties.ledger_key import ledger_key

# The posted verifikat whose party no bank row already names, with their current documents that name a supplier.
_DOCUMENTED = """
  SELECT je.entry_date, je.description, d.extracted_data->'supplier' AS supplier
  FROM journal_entries je
  JOIN document_attachments d
    ON d.journal_entry_id = je.id
   AND d.company_id = CAST(:c AS uuid)
   AND d.is_current_version
   AND jsonb_typeof(d.extracted_data->'supplier') = 'object'
  WHERE je.company_id = CAST(:c AS uuid)
    AND je.status = 'posted'
    AND je.source_type NOT IN ('storno', 'opening_balance', 'year_end', 'vat_settlement')
    AND je.description IS NOT NULL
    AND btrim(je.description) <> ''
    AND NOT EXISTS (
      SELECT 1 FROM transactions t
      WHERE t.journal_entry_id = je.id
        AND t.merchant_name IS NOT NULL
        AND btrim(t.merchant_name) <> ''
    )
"""

_DESCRIPTIONS = text(f"SELECT DISTINCT description FROM ({_DOCUMENTED}) documented")


def _counted(cte: str, field: str) -> str:
  return f"""coalesce((SELECT jsonb_agg(jsonb_build_object('{field}', x.{field}, 'n', x.n) ORDER BY x.n DESC, x.{field})
      FROM {cte} x WHERE x.k = p.k), '[]'::jsonb)"""


def _giros(cte: str) -> str:
  return f"""coalesce((SELECT jsonb_agg(jsonb_build_object('value', x.value, 'n', x.n, 'first_seen', x.first_seen, 'last_seen', x.last_seen)
      ORDER BY x.n DESC, x.value) FROM {cte} x WHERE x.k = p.k), '[]'::jsonb)"""


_EVIDENCE = text(
  f"""
  WITH own AS (
    SELECT normalize_org_number(c.org_number) AS org FROM companies c WHERE c.id = CAST(:c AS uuid)
  ),
  docs AS (
    SELECT keyed.k, e.entry_date,
           normalize_org_number(e.supplier->>'orgNumber') AS org,
           nullif(upper(regexp_replace(coalesce(e.supplier->>'vatNumber', ''), '[^0-9A-Za-z]', '', 'g')), '') AS vat,
           nullif(regexp_replace(coalesce(e.supplier->>'bankgiro', ''), '[^0-9]', '', 'g'), '') AS bankgiro,
           nullif(regexp_replace(coalesce(e.supplier->>'plusgiro', ''), '[^0-9]', '', 'g'), '') AS plusgiro,
           nullif(btrim(e.supplier->>'name'), '') AS name
    FROM ({_DOCUMENTED}) e
    JOIN unnest(CAST(:descriptions AS text[]), CAST(:keys AS text[])) AS keyed(description, k) USING (description)
    WHERE keyed.k <> ''
  ),
  classified AS (
    SELECT d.*, coalesce(d.org IS NOT NULL AND d.org = own.org, false) AS is_self FROM docs d CROSS JOIN own
  ),
  useful AS (SELECT * FROM classified WHERE NOT is_self),
  orgs AS (SELECT k, org, count(*) AS n FROM useful WHERE org IS NOT NULL GROUP BY k, org),
  vats AS (SELECT k, vat, count(*) AS n FROM useful WHERE vat IS NOT NULL GROUP BY k, vat),
  names AS (SELECT k, name, count(*) AS n FROM useful WHERE name IS NOT NULL GROUP BY k, name),
  bg AS (
    SELECT k, bankgiro AS value, count(*) AS n, min(entry_date) AS first_seen, max(entry_date) AS last_seen
    FROM useful WHERE bankgiro IS NOT NULL AND length(bankgiro) BETWEEN 7 AND 8 GROUP BY k, bankgiro
  ),
  pg AS (
    SELECT k, plusgiro AS value, count(*) AS n, min(entry_date) AS first_seen, max(entry_date) AS last_seen
    FROM useful WHERE plusgiro IS NOT NULL AND length(plusgiro) BETWEEN 5 AND 8 GROUP BY k, plusgiro
  ),
  per_key AS (
    SELECT k, count(*) AS docs, count(*) FILTER (WHERE is_self) AS self_docs FROM classified GROUP BY k
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object(
    'key', p.k,
    'docs', p.docs,
    'self_docs', p.self_docs,
    'orgs', {_counted("orgs", "org")},
    'vat_numbers', {_counted("vats", "vat")},
    'names', {_counted("names", "name")},
    'bankgiro', {_giros("bg")},
    'plusgiro', {_giros("pg")}
  ) ORDER BY p.docs DESC, p.k), '[]'::jsonb)::text
  FROM per_key p
"""
)


async def get_ledger_key_evidence(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  """{key, docs, self_docs, orgs, vat_numbers, names, bankgiro, plusgiro} per ledger key. A document from the company itself (its
  own org number, a sales invoice filed as underlag) counts in docs and self_docs only."""
  # The RPC ran as the caller under RLS: a signed-in non-member saw no verifikat.
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None and not await is_company_member(session, UUID(str(company_id)), ctx.user_id):
    return []
  company = {"c": str(company_id)}
  descriptions = list((await session.execute(_DESCRIPTIONS, company)).scalars())
  if not descriptions:
    return []
  keyed = {"descriptions": descriptions, "keys": [ledger_key(description) for description in descriptions]}
  return json.loads((await session.execute(_EVIDENCE, {**company, **keyed})).scalar_one())
