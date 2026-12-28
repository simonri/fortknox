"""The invoice-completion work queue RPCs (db_objects invoicing, python_service), ported statement by statement from
20260921073428_invoice_completion_progress.sql, 20260921135834_fortnox_completion_recovery.sql and
20260921153806_scope_fortnox_completion_retry.sql by invoicing.tests.01 (their pg scenarios are that chunk's rows):
enqueue_invoice_completion_work, claim_invoice_completion_work, save_invoice_completion_page,
load_invoice_completion_candidates, release_invoice_completion_work, block_invoice_completion_work,
retry_invoice_completion_work and invoice_completion_block_status.

The queue holds recovery state only: one work row per company (the lease, the saved discovery cursor and a definitive
provider block) and one entry per local invoice (matching evidence, its retry schedule, the last receipt). Accounting
writes still go through complete_invoice_rows (api.invoices.complete_invoice_rows, with finish_invoice_completion and
lock_invoice_completion_work); discovery never creates invoices or parties.

The functions were granted to the service role only. Here they are worker functions with no route; like
finish_invoice_completion they run on the session as given. Each runs in a savepoint (a RAISE becomes RpcError) under
the functions' `statement_timeout = '8s'` / `lock_timeout = '1s'`.
"""

import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.complete_invoice_rows import _function_timeouts, lock_invoice_completion_work
from api.parties.rpc import RpcError, as_rpc

_BLOCK_REASONS = ("PROVIDER_AUTH_EXPIRED", "PROVIDER_LICENSE_MISSING", "PROVIDER_RESOURCE_FORBIDDEN")
_PAGE_LIMIT = 1000
# The candidates' numeric columns: to_jsonb writes an integral numeric as a JSON integer, so these come back as Decimal.
_NUMERIC_COLUMNS = ("total", "subtotal", "vat_amount", "vat_rate", "exchange_rate")

# The consent a company's work runs under: its newest live consent whose token is not older than the 45-day age gate.
_ACCOUNT_KEY = "COALESCE(NULLIF(regexp_replace(c.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''), c.id::text)"
_LIVE_TOKEN = "c.status = 1 AND c.provider IS NOT NULL AND (t.token_expires_at IS NULL OR t.token_expires_at > now() - interval '45 days')"


def _eq3(a: Any, b: Any) -> bool | None:
  return None if a is None or b is None else a == b


def _and3(*values: bool | None) -> bool | None:
  if False in values:
    return False
  return None if None in values else True


def _or3(*values: bool | None) -> bool | None:
  if True in values:
    return True
  return None if None in values else False


def _text(record: dict[str, Any], key: str) -> str | None:
  """jsonb `->>`: a string as itself, JSON null or a missing key as NULL, any other value as its JSON text."""
  value = record.get(key)
  if value is None or isinstance(value, str):
    return value
  return json.dumps(value)


@as_rpc
async def enqueue_invoice_completion_work(session: AsyncSession) -> int:
  """One work row for each company with a live provider consent that has none yet (at most 500 per call), then the
  due companies with no candidate at all marked idle (20261028042247) until their earliest entry falls due, at most
  24 hours; the claim then looks only at invoices created since idle_since. next_attempt_at, and so the queue order,
  is left as it is, and so are rows a live worker holds or a claim has locked."""
  async with _function_timeouts(session):
    result = await session.execute(
      text(f"""
        INSERT INTO invoice_completion_work (company_id, user_id, consent_id, provider, account_key, next_page)
        SELECT DISTINCT ON (c.company_id) c.company_id, co.created_by, c.id, c.provider, {_ACCOUNT_KEY}, 1
        FROM provider_consents c JOIN provider_consent_tokens t ON t.consent_id = c.id JOIN companies co ON co.id = c.company_id
        WHERE {_LIVE_TOKEN}
          AND NOT EXISTS (SELECT 1 FROM invoice_completion_work w WHERE w.company_id = c.company_id)
        ORDER BY c.company_id, c.created_at DESC, c.id LIMIT 500
        ON CONFLICT DO NOTHING
      """)
    )
    await session.execute(
      text("""
        UPDATE invoice_completion_work w
          SET idle_until = LEAST(clock_timestamp() + interval '24 hours', COALESCE(idle.next_due, 'infinity'::timestamptz)),
            idle_since = now() - interval '15 minutes'
          FROM (
            SELECT q.company_id,
              (SELECT min(e.next_attempt_at) FROM invoice_completion_entries e
                WHERE e.company_id = q.company_id AND e.next_attempt_at > clock_timestamp()) AS next_due
            FROM invoice_completion_work q
            WHERE q.next_attempt_at <= clock_timestamp()
              AND (q.idle_until IS NULL OR q.idle_until <= clock_timestamp())
              AND (q.lease_until IS NULL OR q.lease_until < clock_timestamp())
              AND NOT EXISTS (SELECT 1 FROM invoices i LEFT JOIN invoice_completion_entries e
                ON e.company_id = i.company_id AND e.invoice_id = i.id
                WHERE i.company_id = q.company_id AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
                  AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id)
                  AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= clock_timestamp()))
            FOR UPDATE OF q SKIP LOCKED
          ) idle
          WHERE w.company_id = idle.company_id
      """)
    )
    return result.rowcount


@as_rpc
async def claim_invoice_completion_work(session: AsyncSession, worker_id: Any, exclude: Sequence[Any] = ()) -> dict[str, Any] | None:
  """Lease the next due company (3 minutes) that has invoices left to complete, or None. A changed provider account
  or a finished discovery older than a day restarts the scan; a definitive block holds the company until its consent,
  account or (for an auth block) credentials change."""
  async with _function_timeouts(session):
    exclude_ids = [str(x) for x in exclude]
    w = (
      (
        await session.execute(
          text(f"""
            SELECT q.*, q.next_page IS NULL AND q.scanned_at < now() - interval '1 day' AS scan_stale
            FROM invoice_completion_work q
            CROSS JOIN LATERAL (
              SELECT c.id, c.provider, t.credential_revision, {_ACCOUNT_KEY} AS account_key
              FROM provider_consents c JOIN provider_consent_tokens t ON t.consent_id = c.id
              WHERE c.company_id = q.company_id AND {_LIVE_TOKEN}
              ORDER BY c.created_at DESC, c.id LIMIT 1
            ) selected
            WHERE q.company_id <> ALL(CAST(:exclude AS uuid[])) AND q.next_attempt_at <= clock_timestamp()
              AND (q.block_reason IS NULL OR q.consent_id IS DISTINCT FROM selected.id
                OR q.provider <> selected.provider OR q.account_key <> selected.account_key
                OR (q.block_reason = 'PROVIDER_AUTH_EXPIRED' AND q.blocked_revision IS DISTINCT FROM selected.credential_revision))
              AND (q.lease_until IS NULL OR q.lease_until < clock_timestamp())
              AND EXISTS (SELECT 1 FROM provider_consents c JOIN provider_consent_tokens t ON t.consent_id = c.id
                WHERE c.company_id = q.company_id AND {_LIVE_TOKEN})
              -- An idle company (enqueue found no candidate) is asked only about the invoices created since it went
              -- idle; CASE keeps the full anti-join from running for it.
              AND CASE WHEN q.idle_until > clock_timestamp() THEN EXISTS (SELECT 1 FROM invoices i LEFT JOIN invoice_completion_entries e
                ON e.company_id = i.company_id AND e.invoice_id = i.id
                WHERE i.company_id = q.company_id AND i.created_at >= q.idle_since
                  AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
                  AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id)
                  AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= clock_timestamp()))
              ELSE EXISTS (SELECT 1 FROM invoices i LEFT JOIN invoice_completion_entries e
                ON e.company_id = i.company_id AND e.invoice_id = i.id
                WHERE i.company_id = q.company_id AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
                  AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id)
                  AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= clock_timestamp())) END
            ORDER BY q.next_attempt_at, q.updated_at, q.company_id LIMIT 1 FOR UPDATE OF q SKIP LOCKED
          """),
          {"exclude": exclude_ids},
        )
      )
      .mappings()
      .first()
    )
    if w is None:
      return None
    consent = (
      (
        await session.execute(
          text(f"""
            SELECT c.id, co.created_by AS user_id, c.provider, {_ACCOUNT_KEY} AS account_key
            FROM provider_consents c JOIN provider_consent_tokens t ON t.consent_id = c.id JOIN companies co ON co.id = c.company_id
            WHERE c.company_id = :c AND {_LIVE_TOKEN}
            ORDER BY c.created_at DESC, c.id LIMIT 1
          """),
          {"c": w["company_id"]},
        )
      )
      .mappings()
      .first()
    )
    if consent is None:
      # SELECT ... INTO STRICT on no row.
      raise RpcError("query returned no rows", "P0002")
    changed = w["provider"] != consent["provider"] or w["account_key"] != consent["account_key"]
    restart = changed or bool(w["scan_stale"])
    if changed:
      await session.execute(text("UPDATE invoice_completion_entries SET next_attempt_at = now(), attempts = 0 WHERE company_id = :c"), {"c": w["company_id"]})
    claimed = (
      (
        await session.execute(
          text("""
            UPDATE invoice_completion_work SET consent_id = :consent, user_id = :u, provider = :p, account_key = :k,
              scan_id = CASE WHEN :restart THEN gen_random_uuid() ELSE scan_id END,
              next_page = CASE WHEN :restart THEN 1 ELSE next_page END,
              part = CASE WHEN :restart THEN 'invoices' ELSE part END,
              scanned_at = CASE WHEN :restart THEN NULL ELSE scanned_at END,
              block_reason = NULL, blocked_revision = NULL, blocked_at = NULL, block_id = NULL, idle_until = NULL, idle_since = NULL,
              worker_id = CAST(CAST(:w AS text) AS uuid), lease_until = clock_timestamp() + interval '3 minutes'
            WHERE company_id = :c RETURNING *
          """),
          {
            "consent": consent["id"],
            "u": consent["user_id"],
            "p": consent["provider"],
            "k": consent["account_key"],
            "restart": restart,
            "w": str(worker_id),
            "c": w["company_id"],
          },
        )
      )
      .mappings()
      .one()
    )
    return dict(claimed)


@as_rpc
async def save_invoice_completion_page(
  session: AsyncSession,
  company_id: Any,
  worker_id: Any,
  scan_id: Any,
  part: str,
  page: int | None,
  records: Any,
  next_page: int | None,
  next_part: str | None,
) -> None:
  """Record one provider page of the scan under the live lease: each source invoice is matched to a local invoice
  without rows by number and date (a second source key for one invoice in the same scan marks it ambiguous), then
  the cursor moves to the next page, or the scan is done."""
  async with _function_timeouts(session):
    w = await lock_invoice_completion_work(session, company_id, worker_id)
    if (scan_id is not None and str(w["scan_id"]) != str(scan_id)) or (part is not None and w["part"] != part) or w["next_page"] != page:
      raise RpcError("INVOICE_COMPLETION_CURSOR_CONFLICT")
    if records is not None and (not isinstance(records, list) or len(records) > _PAGE_LIMIT):
      raise RpcError("INVOICE_COMPLETION_PAGE_TOO_LARGE")
    for record in records or []:
      if not isinstance(record, dict) or not _text(record, "id") or not _text(record, "invoiceNumber") or not _text(record, "issueDate"):
        continue
      await session.execute(
        text("""
          INSERT INTO invoice_completion_entries (company_id, invoice_id, scan_id, source_id, source_ref)
          SELECT i.company_id, i.id, CAST(:scan AS uuid), CAST(:r AS jsonb) ->> 'id', CAST(:r AS jsonb)
          FROM invoices i WHERE i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
            AND i.invoice_number = CAST(:r AS jsonb) ->> 'invoiceNumber' AND i.invoice_date = CAST(CAST(:r AS jsonb) ->> 'issueDate' AS date)
            AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id)
          ON CONFLICT (company_id, invoice_id) DO UPDATE SET
            ambiguous = CASE WHEN invoice_completion_entries.scan_id = EXCLUDED.scan_id
              THEN invoice_completion_entries.ambiguous OR invoice_completion_entries.source_id <> EXCLUDED.source_id ELSE false END,
            source_ref = CASE WHEN invoice_completion_entries.scan_id = EXCLUDED.scan_id
              AND invoice_completion_entries.source_ref ->> 'creditNote' = 'true' THEN invoice_completion_entries.source_ref ELSE EXCLUDED.source_ref END,
            source_id = EXCLUDED.source_id, scan_id = EXCLUDED.scan_id
        """),
        {"scan": str(w["scan_id"]), "r": json.dumps(record), "c": str(w["company_id"])},
      )
    # SQL three-valued logic: a NULL operand makes the IF condition NULL, which does not raise.
    allowed = _or3(
      _and3(_eq3(next_part, part), _eq3(next_page, None if page is None else page + 1)),
      _and3(_eq3(w["provider"], "bokio"), _eq3(part, "invoices"), _eq3(next_part, "creditNotes"), _eq3(next_page, 1)),
    )
    if next_page is not None and allowed is False:
      raise RpcError("INVOICE_COMPLETION_CURSOR_CONFLICT")
    await session.execute(
      text("""
        UPDATE invoice_completion_work SET next_page = :n, part = COALESCE(:np, part),
          scanned_at = CASE WHEN CAST(:n AS integer) IS NULL THEN clock_timestamp() ELSE NULL END
        WHERE company_id = :c
      """),
      {"n": next_page, "np": next_part, "c": w["company_id"]},
    )


@as_rpc
async def load_invoice_completion_candidates(session: AsyncSession, company_id: Any, worker_id: Any, mapped_only: bool = False) -> list[dict[str, Any]]:
  """The next 25 due invoices without rows, with the source reference to fetch: a single migration mapping (Fortnox
  and Visma only), else the finished scan's unique match. Until the scan is complete no match is trusted."""
  async with _function_timeouts(session):
    w = await lock_invoice_completion_work(session, company_id, worker_id)
    result = (
      await session.execute(
        text("""
          SELECT CAST(COALESCE(jsonb_agg(to_jsonb(c)), '[]') AS text) FROM (
            SELECT i.id, i.user_id, i.customer_id, i.invoice_number, i.invoice_date, i.total, i.subtotal, i.vat_amount,
              i.vat_rate, i.vat_treatment, i.currency, i.exchange_rate,
              COALESCE(e.scan_id = CAST(:scan AS uuid) AND e.ambiguous, false) AS ambiguous,
              COALESCE(mapping.ref, CASE WHEN :scan_done AND e.scan_id = CAST(:scan AS uuid) AND NOT e.ambiguous THEN e.source_ref END) AS source_ref
            FROM invoices i LEFT JOIN invoice_completion_entries e ON e.company_id = i.company_id AND e.invoice_id = i.id
            LEFT JOIN LATERAL (
              SELECT jsonb_build_object('id', min(m.source_id), 'detailId', min(m.source_id),
                'invoiceNumber', i.invoice_number, 'issueDate', i.invoice_date, 'creditNote', false) ref
              FROM migration_source_records m WHERE m.company_id = i.company_id AND m.target_id = i.id
                AND m.provider = :provider AND m.account_key = :account AND m.resource = 'salesInvoices'
                AND :provider IN ('fortnox', 'visma') HAVING count(*) = 1
            ) mapping ON true
            WHERE i.company_id = CAST(:c AS uuid) AND i.document_type = 'invoice' AND (i.status <> 'draft' OR i.total <> 0)
              AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id)
              AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= clock_timestamp())
              AND (NOT :mapped_only OR mapping.ref IS NOT NULL)
            ORDER BY COALESCE(e.next_attempt_at, '-infinity'::timestamptz), i.id LIMIT 25
          ) c
        """),
        {
          "scan": str(w["scan_id"]),
          "scan_done": w["next_page"] is None,
          "provider": w["provider"],
          "account": w["account_key"],
          "c": str(w["company_id"]),
          "mapped_only": bool(mapped_only),
        },
      )
    ).scalar_one()
    rows = json.loads(result, parse_float=Decimal)
    for row in rows:
      for key in _NUMERIC_COLUMNS:
        if isinstance(row.get(key), int):
          row[key] = Decimal(row[key])
    return rows


@as_rpc
async def release_invoice_completion_work(session: AsyncSession, company_id: Any, worker_id: Any, retry_seconds: int = 0) -> None:
  """End the caller's lease, due again after `retry_seconds`. Only the current owner may release; it still works after
  the lease ran out."""
  async with _function_timeouts(session):
    await session.execute(
      text("""
        UPDATE invoice_completion_work SET worker_id = NULL, lease_until = NULL,
          next_attempt_at = clock_timestamp() + make_interval(secs => GREATEST(0, CAST(:s AS integer)))
        WHERE company_id = CAST(:c AS uuid) AND worker_id = CAST(CAST(:w AS text) AS uuid)
      """),
      {"s": retry_seconds, "c": str(company_id), "w": str(worker_id)},
    )


@as_rpc
async def block_invoice_completion_work(session: AsyncSession, company_id: Any, worker_id: Any, consent_id: Any, credential_revision: Any, reason: str) -> bool:
  """Record a definitive Fortnox failure on the company's work, for the credentials the failing call used: a late
  failure of an attempt whose credentials were replaced since, or of a worker that lost its lease, records nothing."""
  if reason is None or reason not in _BLOCK_REASONS:
    raise RpcError("INVOICE_COMPLETION_BLOCK_INVALID")
  async with _function_timeouts(session):
    # Every recovery mutation locks the token row before the work row.
    revision = (
      await session.execute(
        text("""
          SELECT t.credential_revision FROM provider_consent_tokens t JOIN provider_consents c ON c.id = t.consent_id
          WHERE t.consent_id = CAST(CAST(:consent AS text) AS uuid) AND c.company_id = CAST(:c AS uuid) AND c.status = 1 AND c.provider = 'fortnox'
          FOR UPDATE OF t
        """),
        {"consent": None if consent_id is None else str(consent_id), "c": str(company_id)},
      )
    ).first()
    if revision is None or credential_revision is None or str(revision[0]) != str(credential_revision):
      return False
    result = await session.execute(
      text("""
        UPDATE invoice_completion_work SET block_reason = :reason, blocked_revision = :revision,
          blocked_at = clock_timestamp(), block_id = gen_random_uuid(), worker_id = NULL, lease_until = NULL
        WHERE company_id = CAST(:c AS uuid) AND consent_id = CAST(:consent AS uuid) AND worker_id = CAST(CAST(:w AS text) AS uuid)
          AND lease_until > clock_timestamp()
      """),
      {"reason": reason, "revision": revision[0], "c": str(company_id), "consent": str(consent_id), "w": str(worker_id)},
    )
    return result.rowcount == 1


@as_rpc
async def retry_invoice_completion_work(session: AsyncSession, company_id: Any, consent_id: Any, block_id: Any) -> bool:
  """The user's explicit retry of a licence or resource block: clears exactly that block (a stale screen's block id
  matches nothing), keeping the saved discovery and every per-invoice retry delay."""
  async with _function_timeouts(session):
    token = (
      await session.execute(
        text("""
          SELECT t.token_expires_at < now() - interval '45 days' AS expired
          FROM provider_consent_tokens t JOIN provider_consents c ON c.id = t.consent_id
          WHERE c.id = CAST(CAST(:consent AS text) AS uuid) AND c.company_id = CAST(:c AS uuid) AND c.status = 1 AND c.provider = 'fortnox'
          FOR UPDATE OF t
        """),
        {"consent": None if consent_id is None else str(consent_id), "c": str(company_id)},
      )
    ).first()
    if token is None:
      return False
    # Do not clear a licence block into work the age gate can never claim.
    if token.expired:
      raise RpcError("PROVIDER_AUTH_EXPIRED")
    result = await session.execute(
      text("""
        UPDATE invoice_completion_work SET block_reason = NULL, blocked_revision = NULL, blocked_at = NULL, block_id = NULL,
          worker_id = NULL, lease_until = NULL, next_attempt_at = clock_timestamp()
        WHERE company_id = CAST(:c AS uuid) AND consent_id = CAST(:consent AS uuid) AND block_id = CAST(CAST(:b AS text) AS uuid)
          AND block_reason IN ('PROVIDER_LICENSE_MISSING', 'PROVIDER_RESOURCE_FORBIDDEN')
      """),
      {"c": str(company_id), "consent": str(consent_id), "b": None if block_id is None else str(block_id)},
    )
    return result.rowcount == 1


@as_rpc
async def invoice_completion_block_status(session: AsyncSession, company_id: Any) -> dict[str, Any] | None:
  """The block holding the company's completion, while it applies to the current consent and invoices remain to
  complete: {consentId, reason, blockId, blockedAt}, else None."""
  async with _function_timeouts(session):
    status = (
      await session.execute(
        text("""
          SELECT CAST(jsonb_build_object('consentId', w.consent_id, 'reason', w.block_reason, 'blockId', w.block_id, 'blockedAt', w.blocked_at) AS text)
          FROM invoice_completion_work w
          WHERE w.company_id = CAST(:c AS uuid) AND w.block_reason IS NOT NULL
            AND w.consent_id = (SELECT c.id FROM provider_consents c JOIN provider_consent_tokens t ON t.consent_id = c.id
              WHERE c.company_id = w.company_id AND c.status = 1 AND c.provider IS NOT NULL ORDER BY c.created_at DESC, c.id LIMIT 1)
            AND EXISTS (SELECT 1 FROM invoices i WHERE i.company_id = w.company_id AND i.document_type = 'invoice'
              AND (i.status <> 'draft' OR i.total <> 0)
              AND NOT EXISTS (SELECT 1 FROM invoice_items ii WHERE ii.invoice_id = i.id))
        """),
        {"c": str(company_id)},
      )
    ).scalar_one_or_none()
    return None if status is None else json.loads(status)
