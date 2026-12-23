"""Ports of the bank matcher's candidate narrowing and predicates (db_objects: reconciliation, python_service), from
their bodies at f55bc8614: `bank_account_candidate_entries` (20261122160000), `bank_account_candidate_lines`
(20261124150000), `bank_account_unlinked_entries` and `bank_account_unlinked_lines` (20261129103517). Ported early by
platform.delta.08 because `get_unlinked_gl_lines` (api.common.gl_lines) is their composition at the pin.

The narrowing names the verifikat of a window that can be candidates (a superset); the predicate judges every
verifikat it is handed in full (window, status, links, tenant guard), so an id list can only narrow its answer.

Tenancy: Accounted's JWT-role guard (anon/authenticated read only their companies; the service role and direct
connections bypass) reads `app.current_user_id() IS NULL OR ...`, as api.common.gl_lines does: a signed-in non-member
gets no ids and no rows, the trusted server path every company's.

`read_candidate_slices` is src/lib/reconciliation/candidate-slices.ts (ported early by reconciliation.delta.04).
"""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Uuid

from api.reconciliation import db

# Does bank row `t` (its cash account `ca`) settle verifikat `je` on this account? `v` carries the verifikat's
# legacy_null_ok, single_bank_leg and account_net (20260723160000, 20260828220000).
_SETTLES = """
  (
    ca.ledger_account = :account_number
    OR (
      ca.ledger_account IS NULL
      AND (
        v.legacy_null_ok
        OR v.single_bank_leg
        OR sign(t.amount) = 0
        OR sign(v.account_net) = 0
        OR sign(t.amount) = sign(v.account_net)
      )
    )
  )
"""

_CANDIDATE_ENTRIES = text("""
  WITH guard AS (
    -- The lines' tenant guard, up front: a signed-in caller learns nothing, not even ids, about a company it is not a
    -- member of.
    SELECT app.current_user_id() IS NULL OR public.caller_is_company_member(CAST(:company_id AS uuid)) AS allowed
  ),
  ready AS (
    -- ledger_account_days_ready(p_company_id)
    SELECT EXISTS (
      SELECT 1 FROM public.ledger_account_days_companies r WHERE r.company_id = CAST(:company_id AS uuid)
    ) AS indexed
  ),
  legacy AS MATERIALIZED (
    SELECT NOT EXISTS (
      SELECT 1
      FROM public.cash_accounts pca
      WHERE pca.company_id = CAST(:company_id AS uuid)
        AND pca.is_primary
        AND pca.ledger_account <> :account_number
    ) AS legacy_null_ok
  ),
  -- Verifikat a bank row on this account (or an unassigned row, where those settle every account) points at.
  settled_here AS MATERIALIZED (
    SELECT t.journal_entry_id AS id
    FROM public.transactions t
    LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
    WHERE NOT CAST(:include_matched AS boolean)
      AND t.company_id = CAST(:company_id AS uuid)
      AND t.journal_entry_id IS NOT NULL
      AND (
        ca.ledger_account = :account_number
        OR (ca.ledger_account IS NULL AND (SELECT g.legacy_null_ok FROM legacy g))
      )
  )
  SELECT coalesce(array_agg(x.id ORDER BY x.id), '{}'::uuid[]) AS ids
  FROM (
    -- Posted and reversed verifikat with a line on the account: the lines predicate drops the reversed ones, the IB
    -- and the storno.
    SELECT a.journal_entry_id AS id
    FROM public.ledger_account_entries a
    WHERE (SELECT indexed FROM ready)
      AND a.company_id = CAST(:company_id AS uuid)
      AND a.fiscal_period_id IN (SELECT fp.id FROM public.fiscal_periods fp WHERE fp.company_id = CAST(:company_id AS uuid))
      AND a.account_number = :account_number
      AND a.entry_date >= coalesce(CAST(:date_from AS date), '-infinity'::date)
      AND a.entry_date <= coalesce(CAST(:date_to AS date), 'infinity'::date)
      AND a.journal_entry_id NOT IN (SELECT s.id FROM settled_here s)
    UNION ALL
    SELECT e.id
    FROM public.journal_entries e
    WHERE NOT (SELECT indexed FROM ready)
      AND e.company_id = CAST(:company_id AS uuid)
      AND e.status IN ('posted', 'reversed')
      AND e.entry_date >= coalesce(CAST(:date_from AS date), '-infinity'::date)
      AND e.entry_date <= coalesce(CAST(:date_to AS date), 'infinity'::date)
      AND NOT EXISTS (SELECT 1 FROM settled_here s WHERE s.id = e.id)
  ) x
  WHERE (SELECT allowed FROM guard)
""")

_CANDIDATE_LINES_SQL = f"""
  WITH hits AS MATERIALIZED (
    SELECT c.id AS entry_id, x.id, x.debit_amount, x.credit_amount, x.line_description
    FROM unnest(:entry_ids) AS c(id)
    CROSS JOIN LATERAL (
      SELECT l.id, l.debit_amount, l.credit_amount, l.line_description
      FROM public.journal_entry_lines l
      WHERE l.journal_entry_id = c.id
        AND l.account_number = :account_number
      OFFSET 0
    ) x
  )
  SELECT
    jel.id AS line_id,
    je.id AS journal_entry_id,
    jel.debit_amount,
    jel.credit_amount,
    jel.line_description,
    je.entry_date,
    je.voucher_number,
    je.voucher_series,
    je.description AS entry_description,
    je.source_type,
    (
      (
        SELECT count(*)
        FROM public.transactions t
        LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
        WHERE t.journal_entry_id = je.id
          AND t.company_id = CAST(:company_id AS uuid)
          AND {_SETTLES}
      ) + (
        SELECT count(*)
        FROM public.transaction_voucher_links l
        JOIN public.transactions t ON t.id = l.transaction_id
        LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
        WHERE l.journal_entry_id = je.id
          AND l.company_id = CAST(:company_id AS uuid)
          AND t.journal_entry_id IS DISTINCT FROM je.id
          AND {_SETTLES}
      )
    )::int AS linked_transaction_count,
    r.remaining_amount
  FROM hits jel
  CROSS JOIN LATERAL (
    SELECT x.id, x.company_id, x.entry_date, x.voucher_number, x.voucher_series,
           x.description, x.source_type, x.status, x.correction_of_id
    FROM public.journal_entries x
    WHERE x.id = jel.entry_id
    OFFSET 0
  ) je
  CROSS JOIN LATERAL (
    SELECT
      NOT EXISTS (
        SELECT 1
        FROM public.cash_accounts pca
        WHERE pca.company_id = CAST(:company_id AS uuid)
          AND pca.is_primary
          AND pca.ledger_account <> :account_number
      ) AS legacy_null_ok,
      (
        SELECT count(DISTINCT ca4.ledger_account)
        FROM public.journal_entry_lines jel2
        JOIN public.cash_accounts ca4
          ON ca4.company_id = CAST(:company_id AS uuid)
         AND ca4.ledger_account = jel2.account_number
        WHERE jel2.journal_entry_id = je.id
      ) < 2 AS single_bank_leg,
      (
        SELECT COALESCE(sum(jel3.debit_amount - jel3.credit_amount), 0)
        FROM public.journal_entry_lines jel3
        WHERE jel3.journal_entry_id = je.id
          AND jel3.account_number = :account_number
      ) AS account_net
  ) v
  CROSS JOIN LATERAL (
    SELECT CASE
      WHEN count(*) > 0
        AND bool_and(COALESCE(
          l.role = 'bank_line' AND ca.ledger_account = :account_number AND ca.currency = 'SEK',
          false))
      THEN round(v.account_net - sum(l.allocated_amount), 2)
    END AS remaining_amount
    FROM public.transaction_voucher_links l
    JOIN public.transactions t ON t.id = l.transaction_id
    LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
    WHERE l.journal_entry_id = je.id
      AND l.company_id = CAST(:company_id AS uuid)
  ) r
  WHERE je.company_id = CAST(:company_id AS uuid)
    AND je.status = 'posted'
    -- An ingående balans is an opening_balance verifikat on a fiscal year's first day, account_ib_floor's rule. One
    -- labelled so on any other day (marked as IB before 20261006121003) is an ordinary verifikat.
    AND (
      je.source_type IS DISTINCT FROM 'opening_balance'
      OR NOT EXISTS (
        SELECT 1 FROM public.fiscal_periods fp
        WHERE fp.company_id = CAST(:company_id AS uuid)
          AND fp.period_start = je.entry_date
      )
    )
    AND je.source_type IS DISTINCT FROM 'storno'
    -- A rättelse dated in a later open period for a verifikat whose own date took no write: where the original is
    -- still posted and its storno and the corrected verifikat share one day and cancel on this account, neither is
    -- bank work (20261124150000).
    AND NOT (
      je.source_type = 'correction'
      AND EXISTS (
        SELECT 1
        FROM public.journal_entries o
        JOIN public.journal_entries s
          ON s.reverses_id = o.id
         AND s.company_id = CAST(:company_id AS uuid)
         AND s.source_type = 'storno'
         AND s.status = 'posted'
         AND s.entry_date = je.entry_date
        WHERE o.id = je.correction_of_id
          AND o.company_id = CAST(:company_id AS uuid)
          AND o.status = 'posted'
          AND (
            SELECT COALESCE(sum(pl.debit_amount - pl.credit_amount), 0)
            FROM public.journal_entry_lines pl
            WHERE pl.journal_entry_id IN (s.id, je.id)
              AND pl.account_number = :account_number
          ) = 0
      )
    )
    AND (CAST(:date_from AS date) IS NULL OR je.entry_date >= CAST(:date_from AS date))
    AND (CAST(:date_to AS date) IS NULL OR je.entry_date <= CAST(:date_to AS date))
    AND (
      CAST(:include_matched AS boolean)
      OR (
        NOT EXISTS (
          SELECT 1
          FROM public.transactions t
          LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
          WHERE t.journal_entry_id = je.id
            AND t.company_id = CAST(:company_id AS uuid)
            AND {_SETTLES}
        )
        AND (
          NOT EXISTS (
            SELECT 1
            FROM public.transaction_voucher_links l
            JOIN public.transactions t ON t.id = l.transaction_id
            LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
            WHERE l.journal_entry_id = je.id
              AND l.company_id = CAST(:company_id AS uuid)
              AND {_SETTLES}
          )
          OR abs(r.remaining_amount) >= 0.005
        )
      )
    )
    -- Tenant guard: a signed-in caller reads only its own companies; the trusted server path (no user) bypasses.
    AND (app.current_user_id() IS NULL OR je.company_id IN (SELECT public.user_company_ids()))
  ORDER BY je.entry_date, je.voucher_number
"""

_ENTRY_IDS = bindparam("entry_ids", type_=ARRAY(Uuid()))
_CANDIDATE_LINES = text(_CANDIDATE_LINES_SQL).bindparams(_ENTRY_IDS)

# The holders are the rows whose pointer names the verifikat and the rows a voucher link ties to it. linked_elsewhere:
# some row holds it and none of the rows on this account does (linked_transaction_count 0). A verifikat that a row of
# an account it has no line on holds (stray) stays off the list: which of its lines that row books cannot be told.
_UNLINKED_LINES = text(f"""
  SELECT
    g.line_id,
    g.journal_entry_id,
    g.debit_amount,
    g.credit_amount,
    g.line_description,
    g.entry_date,
    g.voucher_number,
    g.voucher_series,
    g.entry_description,
    g.source_type,
    g.remaining_amount,
    h.held AND g.linked_transaction_count = 0 AS linked_elsewhere
  FROM ({_CANDIDATE_LINES_SQL}) g
  CROSS JOIN LATERAL (
    SELECT
      count(*) > 0 AS held,
      coalesce(bool_or(
        ca.ledger_account IS NOT NULL
        AND NOT EXISTS (
          SELECT 1
          FROM public.journal_entry_lines jl
          WHERE jl.journal_entry_id = g.journal_entry_id
            AND jl.account_number = ca.ledger_account
        )
      ), false) AS stray
    FROM (
      SELECT t.cash_account_id
      FROM public.transactions t
      WHERE t.journal_entry_id = g.journal_entry_id
        AND t.company_id = CAST(:company_id AS uuid)
      UNION ALL
      SELECT t.cash_account_id
      FROM public.transaction_voucher_links l
      JOIN public.transactions t ON t.id = l.transaction_id
      WHERE l.journal_entry_id = g.journal_entry_id
        AND l.company_id = CAST(:company_id AS uuid)
    ) holder
    LEFT JOIN public.cash_accounts ca ON ca.id = holder.cash_account_id
  ) h
  WHERE NOT h.stray
  ORDER BY g.entry_date, g.voucher_number
""").bindparams(_ENTRY_IDS)


def _params(company_id: UUID | str, account_number: str, date_from: date | None, date_to: date | None) -> dict[str, Any]:
  return {"company_id": str(company_id), "account_number": account_number, "date_from": date_from, "date_to": date_to}


async def bank_account_candidate_entries(
  session: AsyncSession,
  company_id: UUID | str,
  account_number: str,
  date_from: date | None,
  date_to: date | None,
  include_matched: bool,
) -> list[UUID]:
  """The verifikat of the window that can be candidates on the account, in id order (a superset: the lines decide).
  Read from ledger_account_entries once the company's ledger index is built, else from journal_entries."""
  result = await session.execute(_CANDIDATE_ENTRIES, {**_params(company_id, account_number, date_from, date_to), "include_matched": include_matched})
  return list(result.scalar_one())


async def bank_account_candidate_lines(
  session: AsyncSession,
  company_id: UUID | str,
  account_number: str,
  date_from: date | None,
  date_to: date | None,
  include_matched: bool,
  entry_ids: list[UUID],
) -> list[dict[str, Any]]:
  """The candidate lines on the account among `entry_ids`' verifikat, each with linked_transaction_count and
  remaining_amount, in entry_date then voucher_number order."""
  result = await session.execute(
    _CANDIDATE_LINES, {**_params(company_id, account_number, date_from, date_to), "include_matched": include_matched, "entry_ids": entry_ids}
  )
  return [dict(row._mapping) for row in result]


async def bank_account_unlinked_entries(
  session: AsyncSession, company_id: UUID | str, account_number: str, date_from: date | None, date_to: date | None
) -> list[UUID]:
  """The candidate narrowing without the matched verifikat."""
  return await bank_account_candidate_entries(session, company_id, account_number, date_from, date_to, False)


async def bank_account_unlinked_lines(
  session: AsyncSession, company_id: UUID | str, account_number: str, date_from: date | None, date_to: date | None, entry_ids: list[UUID]
) -> list[dict[str, Any]]:
  """bank_account_candidate_lines without the matched ones, less a verifikat a row of an account it has no line on
  holds, each line with linked_elsewhere (the second leg of a transfer)."""
  result = await session.execute(_UNLINKED_LINES, {**_params(company_id, account_number, date_from, date_to), "include_matched": False, "entry_ids": entry_ids})
  return [dict(row._mapping) for row in result]


CANDIDATE_ENTRY_SLICE = 500
"""Verifikat one call of a candidate predicate judges: far inside a statement timeout on the largest account."""


def _line_order(line: Mapping[str, Any]) -> tuple[str, bool, int, str]:
  """compareCandidateLines, the candidate RPCs' order: entry_date, voucher_number, line_id, ascending, NULLs last."""
  number = line["voucher_number"]
  return (line["entry_date"], number is None, number or 0, line["line_id"])


async def read_candidate_slices(predicate: Callable[[list[UUID]], Awaitable[list[dict[str, Any]]]], entry_ids: Sequence[UUID]) -> list[dict[str, Any]]:
  """readCandidateSlices (candidate-slices.ts): `predicate`'s rows for `entry_ids`, handed over in slices, back in the
  candidate RPCs' order (the matcher keeps list order between equal candidates), shaped as PostgREST's JSON. The
  predicate judges every verifikat it is handed in full, so the slices together answer the whole list. The TS had three
  slices in flight; one session runs them one at a time, and a failed one fails the read."""
  lines: list[dict[str, Any]] = []
  for start in range(0, len(entry_ids), CANDIDATE_ENTRY_SLICE):
    lines.extend(db.plain_row(line) for line in await predicate(list(entry_ids[start : start + CANDIDATE_ENTRY_SLICE])))
  return sorted(lines, key=_line_order)


async def read_candidate_lines(
  session: AsyncSession, company_id: UUID | str, account_number: str, date_from: date | None, date_to: date | None, *, include_matched: bool
) -> list[dict[str, Any]]:
  """get_account_gl_lines_for_matching's rows as the RPC's own two halves, each verifikat judged once (crm#2150)."""
  ids = await bank_account_candidate_entries(session, company_id, account_number, date_from, date_to, include_matched)
  return await read_candidate_slices(
    lambda part: bank_account_candidate_lines(session, company_id, account_number, date_from, date_to, include_matched, part), ids
  )


async def read_unlinked_lines(
  session: AsyncSession, company_id: UUID | str, account_number: str, date_from: date | None, date_to: date | None
) -> list[dict[str, Any]]:
  """get_unlinked_gl_lines' rows, read the same way."""
  ids = await bank_account_unlinked_entries(session, company_id, account_number, date_from, date_to)
  return await read_candidate_slices(lambda part: bank_account_unlinked_lines(session, company_id, account_number, date_from, date_to, part), ids)
