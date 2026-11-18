"""Port of the `get_account_gl_lines_for_matching(p_company_id, p_account_number, p_date_from, p_date_to,
p_include_matched)` RPC (db_objects: reconciliation, python_service), from its latest body in migration
20260923150000_gl_lines_offer_correction_vouchers.

Posted lines on the account as bank-match candidates, each with how many bank transactions already settle the voucher
ON THIS ACCOUNT (linked_transaction_count). A transaction on another cash account does not mark the voucher matched
here (#1026); a NULL / unresolvable cash account counts everywhere except the one shape where it provably cannot be
this account's leg: a non-primary account, an own-account-transfer voucher and a contradicting sign
(20260828220000). Junction-linked transactions count like pointer-linked ones (20260824190000). Storno and opening
balance vouchers are never candidates; corrections are (20260923150000).

Tenancy: the JWT-role guard (anon/authenticated read only their companies, the service role and direct connections
bypass) reads `app.current_user_id() IS NULL OR caller_is_company_member(company)`, as platform.tests.02 ported its
twin get_unlinked_gl_lines (api.common.gl_lines): a signed-in non-member gets no rows, the trusted server path every
company's.
"""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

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

_MATCHING = text(f"""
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
          AND t.company_id = :company_id
          AND {_SETTLES}
      ) + (
        SELECT count(*)
        FROM public.transaction_voucher_links l
        JOIN public.transactions t ON t.id = l.transaction_id
        LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
        WHERE l.journal_entry_id = je.id
          AND l.company_id = :company_id
          AND t.journal_entry_id IS DISTINCT FROM je.id
          AND {_SETTLES}
      )
    )::int AS linked_transaction_count
  FROM public.journal_entry_lines jel
  JOIN public.journal_entries je ON je.id = jel.journal_entry_id
  CROSS JOIN LATERAL (
    SELECT
      NOT EXISTS (
        SELECT 1
        FROM public.cash_accounts pca
        WHERE pca.company_id = :company_id
          AND pca.is_primary
          AND pca.ledger_account <> :account_number
      ) AS legacy_null_ok,
      (
        SELECT count(DISTINCT ca4.ledger_account)
        FROM public.journal_entry_lines jel2
        JOIN public.cash_accounts ca4
          ON ca4.company_id = :company_id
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
  WHERE jel.account_number = :account_number
    AND je.company_id = :company_id
    AND je.status = 'posted'
    AND je.source_type IS DISTINCT FROM 'opening_balance'
    AND je.source_type IS DISTINCT FROM 'storno'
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
            AND t.company_id = :company_id
            AND {_SETTLES}
        )
        AND NOT EXISTS (
          SELECT 1
          FROM public.transaction_voucher_links l
          JOIN public.transactions t ON t.id = l.transaction_id
          LEFT JOIN public.cash_accounts ca ON ca.id = t.cash_account_id
          WHERE l.journal_entry_id = je.id
            AND l.company_id = :company_id
            AND {_SETTLES}
        )
      )
    )
    -- Tenant guard: a signed-in caller may only read its own companies; the trusted server path (no user) bypasses.
    AND (app.current_user_id() IS NULL OR public.caller_is_company_member(je.company_id))
  ORDER BY je.entry_date, je.voucher_number, jel.id
""")


def _as_date(value: date | str | None) -> date | None:
  """`p_date_from: dateFrom || null`: an empty string is no bound; an ISO string is the date it names."""
  if not value:
    return None
  return value if isinstance(value, date) else date.fromisoformat(value)


async def get_account_gl_lines_for_matching(
  session: AsyncSession,
  company_id: UUID | str,
  account_number: str = "1930",
  date_from: date | str | None = None,
  date_to: date | str | None = None,
  *,
  include_matched: bool = False,
) -> list[dict[str, Any]]:
  """The RPC's rows as dicts (line_id, journal_entry_id, debit_amount, credit_amount, line_description, entry_date,
  voucher_number, voucher_series, entry_description, source_type, linked_transaction_count), in entry_date,
  voucher_number, line_id order: the order fetchGLLinesForMatching asked PostgREST for."""
  result = await session.execute(
    _MATCHING,
    {
      "company_id": str(company_id),
      "account_number": account_number,
      "date_from": _as_date(date_from),
      "date_to": _as_date(date_to),
      "include_matched": include_matched,
    },
  )
  return [dict(row._mapping) for row in result]
