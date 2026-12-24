# ruff: noqa: E501 (the scenario statements are kept on single lines, as the scripts' SQL wrote them)
"""Ports of five pg suites that ran a SQL scenario script in one rolled-back transaction (invoicing.tests.01):

- invoice-completion-progress.pg.test.ts (tests/pg/sql/invoice-completion-progress.sql, 1 case) and
  invoice-completion-recovery.pg.test.ts (tests/pg/sql/invoice-completion-recovery.sql, 1 case): the completion work
  queue, run against its Python port (api.invoices.completion_work, ported by this chunk) with complete_invoice_rows,
  complete_invoice_rows_with_history and finish_invoice_completion (api.invoices.complete_invoice_rows). The `session`
  fixture is the script's transaction; each RPC call runs in a savepoint, so a refused call is the script's
  `BEGIN ... EXCEPTION` block.
- invoice-completion-end.pg.test.ts and invoice-completion-drafts.pg.test.ts (tests/pg/sql/invoice-completion-end.sql and
  invoice-completion-drafts.sql, 1 case each; ported early by invoicing.delta.18): the end condition, the idle mark and
  the imported drafts without rows, on the same queue.
- provider-migration-credit-note-counts.pg.test.ts (tests/pg/sql/provider-migration-credit-note-counts.sql, 1 case):
  provider_migration_counts and the provider-migration job RPCs are import_export's PortStubs, so the scenario is
  marked needs_stub and runs once import_export lands.

The scripts switched roles: `SET LOCAL ROLE service_role` is the user-less session (the trusted worker path) and an
authenticated `sub` is `as_user`. Dropped from the scripts: the has_function_privilege / has_table_privilege asserts
on the grants (no roles or grants, PLAN 4.1 step 4; the RPCs are Python, which the progress case pins by checking that
no SQL function of that name remains), and the counts script's RLS read of the counts by member and outsider, which
asserted the migration tables' company policies (CompanyScoped, the generic tests/tenancy scope).
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import completion_work as queue
from api.invoices.complete_invoice_rows import complete_invoice_rows_rpc, complete_invoice_rows_with_history_rpc, finish_invoice_completion
from api.migration_providers import service as migration
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import as_user, insert_company, insert_company_member, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROWS: list[dict[str, Any]] = [{"description": "Synthetic line", "line_total": 1000, "vat_rate": 25, "vat_amount": 250}]


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def rejects(session: AsyncSession, call: Any, message: str) -> RpcError:
  """A refused RPC call whose message contains `message` (the script's `SQLERRM LIKE '%...%'`)."""
  with pytest.raises(RpcError) as raised:
    await call
  assert message in raised.value.message
  return raised.value


async def excluded(session: AsyncSession, *keep: UUID) -> list[UUID]:
  """The script's `SELECT array_agg(company_id) FROM invoice_completion_work WHERE company_id NOT IN (keep)`."""
  rows = await session.execute(text("SELECT company_id FROM invoice_completion_work WHERE NOT (company_id = ANY(:k))"), {"k": list(keep)})
  return [r[0] for r in rows]


async def insert_invoice(
  session: AsyncSession,
  u: UUID,
  company: UUID,
  customer: UUID,
  number: str | None,
  *,
  invoice_id: UUID | None = None,
  subtotal: int = 1000,
  vat: int = 250,
  total: int = 1250,
  status: str = "sent",
) -> UUID:
  invoice_id = invoice_id or uuid4()
  await run(
    session,
    """
    INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status)
    VALUES (:id, :u, :c, :cu, :n, 'invoice', '2026-09-01', '2026-10-01', 'SEK', :sub, :vat, :tot, 'standard_25', 25, :st)
    """,
    id=invoice_id,
    u=u,
    c=company,
    cu=customer,
    n=number,
    sub=subtotal,
    vat=vat,
    tot=total,
    st=status,
  )
  return invoice_id


async def insert_customer(session: AsyncSession, u: UUID, company: UUID, name: str = "Synthetic customer") -> UUID:
  customer = uuid4()
  await run(
    session,
    "INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, :n, 'swedish_business')",
    id=customer,
    u=u,
    c=company,
    n=name,
  )
  return customer


async def insert_consent(session: AsyncSession, company: UUID, org_number: str, *, provider: str = "fortnox", name: str = "Synthetic consent") -> UUID:
  consent = uuid4()
  await run(
    session,
    "INSERT INTO provider_consents (id, company_id, name, status, provider, org_number) VALUES (:id, :c, :n, 1, :p, :o)",
    id=consent,
    c=company,
    n=name,
    p=provider,
    o=org_number,
  )
  return consent


async def items_of(session: AsyncSession, invoice_id: UUID) -> int:
  return await scalar(session, "SELECT count(*) FROM invoice_items WHERE invoice_id = :i", i=invoice_id)


async def test_invoice_completion_progress_script(session: AsyncSession) -> None:
  """resumes discovery, fences stale workers, preserves ambiguity and commits cron/wizard rows and history atomically"""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic completion A")
  co2 = await insert_company(session, u, name="Synthetic completion B")
  await insert_company_member(session, co, u)
  await insert_company_member(session, co2, u)
  customer = await insert_customer(session, u, co)
  consent = await insert_consent(session, co, "synthetic-a")
  consent2 = await insert_consent(session, co2, "synthetic-b")
  for c in (consent, consent2):
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 'synthetic-token')", c=c)
  a = await insert_invoice(session, u, co, customer, "source-a", subtotal=1250, vat=0)
  b = await insert_invoice(session, u, co, customer, "source-b", subtotal=1250, vat=0)
  worker, next_worker = uuid4(), uuid4()

  await queue.enqueue_invoice_completion_work(session)
  assert await scalar(session, "SELECT count(*) FROM invoice_completion_work WHERE company_id = :c", c=co) == 1, "enqueue is company-scoped"
  skip = await excluded(session, co)
  w = await queue.claim_invoice_completion_work(session, worker, skip)
  assert w is not None and w["company_id"] == co, "claim eligible company"
  scan = w["scan_id"]
  assert await queue.claim_invoice_completion_work(session, next_worker, skip) is None, "a live lease cannot be claimed twice"

  await queue.save_invoice_completion_page(
    session,
    co,
    worker,
    scan,
    "invoices",
    1,
    [{"id": "first", "detailId": "first", "invoiceNumber": "source-a", "issueDate": "2026-09-01", "creditNote": False}],
    2,
    "invoices",
  )
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert candidates[0]["source_ref"] is None and candidates[1]["source_ref"] is None, "incomplete scans cannot establish unique matches"
  assert candidates[0]["total"] == Decimal("1250.00") and isinstance(candidates[0]["total"], Decimal), "money columns come back as Decimal"
  await queue.release_invoice_completion_work(session, co, worker)
  w = await queue.claim_invoice_completion_work(session, next_worker, skip)
  assert w is not None and w["next_page"] == 2 and w["scan_id"] == scan, "resume at persisted page"
  await rejects(session, queue.save_invoice_completion_page(session, co, worker, scan, "invoices", 2, [], None, "invoices"), "LEASE_LOST")
  worker = next_worker
  await queue.save_invoice_completion_page(
    session,
    co,
    worker,
    scan,
    "invoices",
    2,
    [
      {"id": "second", "detailId": "second", "invoiceNumber": "source-a", "issueDate": "2026-09-01", "creditNote": False},
      {"id": "source-b-id", "detailId": "source-b-id", "invoiceNumber": "source-b", "issueDate": "2026-09-01", "creditNote": False},
    ],
    None,
    "invoices",
  )
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert any(c["id"] == str(a) and c["ambiguous"] for c in candidates), "duplicate source keys on different pages are ambiguous"
  assert any(c["id"] == str(b) and (c["source_ref"] or {}).get("id") == "source-b-id" for c in candidates), "unique source survives a resumed scan"

  r = await finish_invoice_completion(session, co, worker, a, "ambiguous")
  assert r["status"] == "ambiguous", "record non-progress reason"
  assert await scalar(
    session, "SELECT next_attempt_at > now() + interval '23 hours' FROM invoice_completion_entries WHERE company_id = :c AND invoice_id = :i", c=co, i=a
  ), "unmatchable invoice has an explicit retry schedule"
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert [c["id"] for c in candidates] == [str(b)], "non-progress work cannot starve healthy work"

  expected_event_id = uuid4()
  occurred_at = await scalar(session, "SELECT now()")
  event: dict[str, Any] = {
    "event_id": str(expected_event_id),
    "company_id": str(co),
    "aggregate_id": str(b),
    "correlation_id": str(worker),
    "event_type": "InvoiceRowsCompleted",
    "occurred_at": occurred_at.isoformat(),
    "actor": {"type": "cron", "id": "complete-invoice-lines"},
    "payload": {
      "source": "complete-invoice-lines",
      "provider": "fortnox",
      "consent_id": str(consent),
      "rows": 1,
      "header_updated": False,
      "header_before": None,
      "header_after": None,
    },
  }
  # Event failure must roll back the invoice write in the same transaction.
  await rejects(session, finish_invoice_completion(session, co, worker, b, "written", ROWS, None, {**event, "event_type": "invalid"}), "EVENT_INVALID")
  assert await items_of(session, b) == 0, "history failure rolled back rows"
  r = await finish_invoice_completion(session, co, worker, b, "written", ROWS, None, event)
  assert r["status"] == "written", "completion wrote rows"
  assert await items_of(session, b) == 1, "exactly one invoice row"
  assert await scalar(session, "SELECT count(*) FROM processing_history WHERE event_id = :e AND aggregate_id = :b", e=expected_event_id, b=b) == 1, (
    "history was committed"
  )
  receipt = await scalar(session, "SELECT receipt FROM invoice_completion_entries WHERE company_id = :c AND invoice_id = :b", c=co, b=b)
  assert receipt == r, "receipt reconciles a lost HTTP response"
  assert await finish_invoice_completion(session, co, worker, b, "written", ROWS, None, event) == r, "replaying the same operation returns its receipt"
  assert await queue.load_invoice_completion_candidates(session, co, worker, False) == [], "completed rows disappear without offset pagination"
  assert (await complete_invoice_rows_rpc(session, co, b, ROWS, None))["wrote"] is False, "wizard after cron remains idempotent"

  # A row completed by the wizard before the cron is never counted twice.
  duplicate_invoice = await insert_invoice(session, u, co, customer, "wizard-first")
  await complete_invoice_rows_rpc(session, co, duplicate_invoice, ROWS, None)
  r = await finish_invoice_completion(session, co, worker, duplicate_invoice, "written", ROWS, None, event)
  assert r["status"] == "already_filled", "wizard winner is distinguished from own completion"
  assert await items_of(session, duplicate_invoice) == 1, "no duplicate rows"

  # The grants asserts: session users could not bypass the worker. The RPC is a worker function, no SQL function.
  assert await scalar(session, "SELECT to_regprocedure('public.finish_invoice_completion(uuid,uuid,uuid,text,jsonb,jsonb,jsonb)')") is None
  await rejects(session, finish_invoice_completion(session, co, worker, uuid4(), "unmatched"), "INVOICE_NOT_FOUND")

  # A trustworthy source identity bypasses the register only within the same provider, account, resource and
  # company. Multiple identities are not safe.
  mapped = await insert_invoice(session, u, co, customer, "mapped")
  source_record = "INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id) VALUES (:c, :u, 'fortnox', :k, :r, :s, :t)"
  for company, key, resource, source in (
    (co, "wrong-account", "salesInvoices", "wrong-source"),
    (co2, "synthetica", "salesInvoices", "wrong-company"),
    (co, "synthetica", "supplierInvoices", "wrong-resource"),
  ):
    await run(session, source_record, c=company, u=u, k=key, r=resource, s=source, t=mapped)
  assert await queue.load_invoice_completion_candidates(session, co, worker, True) == [], "source mapping scope is mandatory"
  await run(session, source_record, c=co, u=u, k="synthetica", r="salesInvoices", s="right-source", t=mapped)
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, True)
  assert candidates[0]["source_ref"]["detailId"] == "right-source", "stable identity enables direct retrieval"
  await run(session, source_record, c=co, u=u, k="synthetica", r="salesInvoices", s="second-source", t=mapped)
  assert await queue.load_invoice_completion_candidates(session, co, worker, True) == [], "multiple source identities require discovery"

  # Candidate batches stay bounded. The existing unique index establishes local uniqueness across all batches, while
  # provider keys need the scan.
  await run(
    session,
    """
    INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, currency, subtotal, vat_amount, total, vat_treatment, vat_rate, status)
    SELECT :u, :c, :cu, 'batch-' || n, 'invoice', '2026-09-01', '2026-10-01', 'SEK', 1000, 250, 1250, 'standard_25', 25, 'sent' FROM generate_series(1, 30) n
    """,
    u=u,
    c=co,
    cu=customer,
  )
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert len(candidates) == 25, "candidate selection is bounded"
  async with refused(session) as refusal:
    await insert_invoice(session, u, co, customer, candidates[0]["invoice_number"])
  assert refusal.sqlstate == "23505", "local duplicate was accepted"

  # Work released now goes behind an older company, regardless of backlog size.
  other_customer = await insert_customer(session, u, co2, "Synthetic second customer")
  await insert_invoice(session, u, co2, other_customer, "other")
  await queue.release_invoice_completion_work(session, co, worker)
  next_work = await queue.claim_invoice_completion_work(session, uuid4(), await excluded(session, co, co2))
  assert next_work is not None and next_work["company_id"] == co2, "a resumed large company does not monopolize the queue"

  # Clearing operational recovery state never deletes the accounting results and must not leave child evidence
  # blocking an otherwise permitted cleanup.
  await run(session, "DELETE FROM invoice_completion_work WHERE company_id = :c", c=co)
  assert await scalar(session, "SELECT count(*) FROM invoice_completion_entries WHERE company_id = :c", c=co) == 0, "recovery entries follow their parent"
  assert await items_of(session, b) == 1, "completed invoice rows survive recovery cleanup"
  assert await scalar(session, "SELECT count(*) FROM processing_history WHERE event_id = :e", e=expected_event_id) == 1, (
    "processing history survives recovery cleanup"
  )

  # The wizard uses the same atomic write without requiring a cron lease.
  event = {
    **event,
    "aggregate_id": str(mapped),
    "payload": {**event["payload"], "source": "migration-wizard", "unexpected_private_field": "must not be stored"},
  }
  # Reusing an existing event UUID forces the history INSERT to fail after the invoice RPC has run. Its rows must roll back too.
  duplicate_event = await rejects(session, complete_invoice_rows_with_history_rpc(session, co, mapped, ROWS, None, event), "")
  assert duplicate_event.code == "23505", "duplicate history event was accepted"
  assert await items_of(session, mapped) == 0, "wizard history failure rolls back invoice rows"

  event = {**event, "event_id": str(uuid4())}
  async with as_user(session, u):
    r = await complete_invoice_rows_with_history_rpc(session, co, mapped, ROWS, None, event)
    assert r["wrote"] and r["event_id"] == event["event_id"], "session wizard completes rows and history together"
    stored = (await session.execute(text("SELECT actor, payload FROM processing_history WHERE event_id = :e"), {"e": event["event_id"]})).one()
    assert stored.actor == {"type": "user", "id": str(u)} and "unexpected_private_field" not in stored.payload, (
      "session actor and allowed payload fields are server controlled"
    )
    assert (await complete_invoice_rows_with_history_rpc(session, co, mapped, ROWS, None, event))["wrote"] is False, (
      "wizard retry does not duplicate rows or history"
    )

  stranger = await insert_user(session)
  async with as_user(session, stranger):
    r = await complete_invoice_rows_with_history_rpc(session, co, a, ROWS, None, event)
  assert r["code"] == "FORBIDDEN", "atomic history wrapper retains invoice write authorization"


async def test_save_page_cursor_null_next_part(session: AsyncSession) -> None:
  """Fortknox: the cursor check keeps the SQL's three-valued logic; a NULL next part with the next page is accepted and
  keeps the part, while a page skip still conflicts."""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic completion cursor")
  await insert_company_member(session, co, u)
  consent = await insert_consent(session, co, "synthetic-cursor")
  await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 'synthetic-token')", c=consent)
  await insert_invoice(session, u, co, await insert_customer(session, u, co), "cursor-source")
  worker = uuid4()
  await queue.enqueue_invoice_completion_work(session)
  w = await queue.claim_invoice_completion_work(session, worker, await excluded(session, co))
  assert w is not None and w["next_page"] == 1
  scan = w["scan_id"]

  await rejects(session, queue.save_invoice_completion_page(session, co, worker, scan, "invoices", 1, [], 5, None), "INVOICE_COMPLETION_CURSOR_CONFLICT")
  await queue.save_invoice_completion_page(session, co, worker, scan, "invoices", 1, [], 2, None)
  row = (await session.execute(text("SELECT next_page, part FROM invoice_completion_work WHERE company_id = :c"), {"c": co})).one()
  assert (row.next_page, row.part) == (2, "invoices"), "a NULL next part keeps the part"


async def test_row_less_imported_draft_is_completed(session: AsyncSession) -> None:
  """Fortknox (20261015233500 at the pin): a row-less draft with a non-zero total is an untouched import, so the scan
  matches it and it is a candidate; the empty in-app draft (total 0) is still left alone."""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic completion drafts")
  await insert_company_member(session, co, u)
  consent = await insert_consent(session, co, "synthetic-drafts")
  await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 'synthetic-token')", c=consent)
  customer = await insert_customer(session, u, co)
  imported = await insert_invoice(session, u, co, customer, "imported-draft", status="draft")
  await insert_invoice(session, u, co, customer, "empty-draft", subtotal=0, vat=0, total=0, status="draft")
  worker = uuid4()
  await queue.enqueue_invoice_completion_work(session)
  w = await queue.claim_invoice_completion_work(session, worker, await excluded(session, co))
  assert w is not None
  await queue.save_invoice_completion_page(
    session,
    co,
    worker,
    w["scan_id"],
    "invoices",
    1,
    [
      {"id": "imported-id", "detailId": "imported-id", "invoiceNumber": "imported-draft", "issueDate": "2026-09-01", "creditNote": False},
      {"id": "empty-id", "detailId": "empty-id", "invoiceNumber": "empty-draft", "issueDate": "2026-09-01", "creditNote": False},
    ],
    None,
    "invoices",
  )
  sources = await session.execute(text("SELECT source_id FROM invoice_completion_entries WHERE company_id = :c"), {"c": co})
  assert [r[0] for r in sources] == ["imported-id"], "the scan matches the imported draft only"
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert [(c["id"], (c["source_ref"] or {}).get("id")) for c in candidates] == [(str(imported), "imported-id")], "only the imported draft is a candidate"


async def test_invoice_completion_end_script(session: AsyncSession) -> None:
  """gives up after the cap, skips companies with nothing left and wakes them for new invoices"""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic completion end A")
  co2 = await insert_company(session, u, name="Synthetic completion end B")
  for c, org in ((co, "synthetic-end-a"), (co2, "synthetic-end-b")):
    await insert_company_member(session, c, u)
    consent = await insert_consent(session, c, org)
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 'synthetic-token')", c=consent)
  customer = await insert_customer(session, u, co)
  a = await insert_invoice(session, u, co, customer, "end-a", subtotal=1250, vat=0)
  b = await insert_invoice(session, u, co, customer, "end-b", subtotal=1250, vat=0)
  await insert_invoice(session, u, co2, await insert_customer(session, u, co2), "end-busy", subtotal=1250, vat=0)

  async def entry(check: str, invoice_id: UUID) -> Any:
    return await scalar(session, f"SELECT {check} FROM invoice_completion_entries WHERE company_id = :c AND invoice_id = :i", c=co, i=invoice_id)

  async def work(check: str, company: UUID) -> Any:
    return await scalar(session, f"SELECT {check} FROM invoice_completion_work WHERE company_id = :c", c=company)

  async def make_due(invoice_id: UUID) -> None:
    await run(
      session,
      "UPDATE invoice_completion_entries SET next_attempt_at = now() - interval '1 second' WHERE company_id = :c AND invoice_id = :i",
      c=co,
      i=invoice_id,
    )

  await queue.enqueue_invoice_completion_work(session)
  others = await excluded(session, co, co2)
  skip = [*others, co2]

  # Seven tries that are not progress: the seventh parks the invoice for good.
  for n in range(1, 8):
    worker = uuid4()
    w = await queue.claim_invoice_completion_work(session, worker, skip)
    assert w is not None and w["company_id"] == co, f"company with a due invoice is claimed (try {n})"
    r = await finish_invoice_completion(session, co, worker, a, "provider_empty")
    assert await entry("attempts", a) == n, "each try counts"
    if n < 7:
      assert "gaveUp" not in r, "no give-up before the seventh try"
      assert await entry("next_attempt_at BETWEEN now() + interval '23 hours' AND now() + interval '25 hours'", a), "daily retry before the cap"
      await make_due(a)
    else:
      assert r["gaveUp"] is True and r["attempts"] == 7, "the receipt says it gave up, and after how many tries"
      assert await entry("next_attempt_at = 'infinity'::timestamptz AND outcome = 'provider_empty'", a), "parked for good with its outcome as the reason"
    # b is answered failed every time: hourly, and far from its cap of 24.
    await finish_invoice_completion(session, co, worker, b, "failed")
    if n < 7:
      await make_due(b)
    await queue.release_invoice_completion_work(session, co, worker)
  assert await entry("attempts = 7 AND next_attempt_at < now() + interval '2 hours' AND next_attempt_at <> 'infinity'::timestamptz", b), (
    "a failed try keeps the hourly retry below 24"
  )

  # Give b up too: the company has nothing left to do and is never claimed.
  await run(session, "UPDATE invoice_completion_entries SET attempts = 23 WHERE company_id = :c AND invoice_id = :i", c=co, i=b)
  await make_due(b)
  worker = uuid4()
  w = await queue.claim_invoice_completion_work(session, worker, skip)
  assert w is not None and w["company_id"] == co, "last try of b"
  r = await finish_invoice_completion(session, co, worker, b, "failed")
  assert r["gaveUp"] is True, "24th failed try gives up"
  await queue.release_invoice_completion_work(session, co, worker)
  assert await queue.claim_invoice_completion_work(session, uuid4(), skip) is None, "a company whose invoices all gave up is not claimed"

  # enqueue marks the idle company and leaves the busy one alone; the mark never moves the company in the queue.
  queued_at = await work("next_attempt_at", co)
  await queue.enqueue_invoice_completion_work(session)
  assert await work("idle_until BETWEEN now() + interval '23 hours' AND now() + interval '25 hours' AND idle_since <= now()", co), (
    "a company with no candidate is idle for at most 24 hours"
  )
  assert await work("next_attempt_at", co) == queued_at, "the idle mark keeps the queue order"
  assert await work("idle_until IS NULL AND next_attempt_at <= clock_timestamp()", co2), "a company with a candidate is not marked idle"
  worker2 = uuid4()
  w = await queue.claim_invoice_completion_work(session, worker2, others)
  assert w is not None and w["company_id"] == co2, "the claim finds the busy company"
  await queue.release_invoice_completion_work(session, co2, worker2)

  # An idle company with an entry due sooner is marked only until then.
  await run(session, "UPDATE invoice_completion_work SET idle_until = NULL, idle_since = NULL WHERE company_id = :c", c=co)
  await run(
    session,
    "UPDATE invoice_completion_entries SET next_attempt_at = clock_timestamp() + interval '2 hours', attempts = 1 WHERE company_id = :c AND invoice_id = :i",
    c=co,
    i=a,
  )
  await queue.enqueue_invoice_completion_work(session)
  assert await work("idle_until BETWEEN clock_timestamp() + interval '1 hour' AND clock_timestamp() + interval '3 hours'", co), (
    "idle only until its earliest entry falls due"
  )
  assert await queue.claim_invoice_completion_work(session, uuid4(), skip) is None, "an idle company with nothing new is not claimed"

  # New work is never held back: an invoice created in an idle company is claimable at once, in the company's old place
  # ahead of work released later (co2 was released after co).
  await insert_invoice(session, u, co, customer, "end-late", subtotal=1250, vat=0)
  w = await queue.claim_invoice_completion_work(session, uuid4(), others)
  assert w is not None and w["company_id"] == co, "a new invoice wakes the idle company at once, before later released work"
  assert w["idle_until"] is None and w["idle_since"] is None, "the claim clears the idle mark"


async def test_invoice_completion_drafts_script(session: AsyncSession) -> None:
  """completes an imported draft without rows and leaves an empty in-app draft alone"""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic drafts")
  empty_co = await insert_company(session, u, name="Synthetic empty draft")
  consents: list[UUID] = []
  for c, org in ((co, "synthetic-drafts"), (empty_co, "synthetic-empty")):
    await insert_company_member(session, c, u)
    consents.append(await insert_consent(session, c, org))
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 'synthetic-token')", c=consents[-1])
  consent = consents[0]
  customer = await insert_customer(session, u, co)
  # Imported from the list form only: a total, no rows, and no VAT rate.
  imported = await insert_invoice(session, u, co, customer, "draft-source", subtotal=1250, vat=0, status="draft")
  await run(session, "UPDATE invoices SET vat_rate = NULL WHERE id = :i", i=imported)
  # Begun in the app: no rows, so nothing to total.
  in_app = await insert_invoice(session, u, co, customer, None, subtotal=0, vat=0, total=0, status="draft")
  # A draft with rows is complete, whatever its source.
  written = await insert_invoice(session, u, co, customer, "written-source", status="draft")
  empty_only = await insert_invoice(session, u, empty_co, await insert_customer(session, u, empty_co), None, subtotal=0, vat=0, total=0, status="draft")
  await run(
    session,
    """
    INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
    VALUES (:i, 1, 'Synthetic written line', 1, 'st', 1000, 1000, 25, 250)
    """,
    i=written,
  )

  await queue.enqueue_invoice_completion_work(session)
  others = await excluded(session, co, empty_co)
  worker = uuid4()
  assert await queue.claim_invoice_completion_work(session, worker, [*others, co]) is None, "an empty in-app draft makes no company eligible"
  w = await queue.claim_invoice_completion_work(session, worker, others)
  assert w is not None and w["company_id"] == co, "a row-less draft with a total makes its company eligible"

  revision = await scalar(session, "SELECT credential_revision FROM provider_consent_tokens WHERE consent_id = :c", c=consent)
  assert await queue.block_invoice_completion_work(session, co, worker, consent, revision, "PROVIDER_LICENSE_MISSING"), "record a block"
  block = await queue.invoice_completion_block_status(session, co)
  assert block is not None and block["reason"] == "PROVIDER_LICENSE_MISSING", "a block is shown while an imported draft still waits for its rows"
  assert await queue.retry_invoice_completion_work(session, co, consent, block["blockId"]), "retry clears the block"
  worker = uuid4()
  w = await queue.claim_invoice_completion_work(session, worker, others)
  assert w is not None and w["company_id"] == co, "the retried company is claimed again"

  await queue.save_invoice_completion_page(
    session,
    co,
    worker,
    w["scan_id"],
    "invoices",
    w["next_page"],
    [
      {"id": "src-imported", "detailId": "src-imported", "invoiceNumber": "draft-source", "issueDate": "2026-09-01", "creditNote": False},
      {"id": "src-written", "detailId": "src-written", "invoiceNumber": "written-source", "issueDate": "2026-09-01", "creditNote": False},
    ],
    None,
    "invoices",
  )
  matched = await session.execute(text("SELECT invoice_id FROM invoice_completion_entries WHERE company_id = :c"), {"c": co})
  assert [r[0] for r in matched] == [imported], "the imported draft is matched; neither the empty in-app draft nor a draft with rows is"
  candidates = await queue.load_invoice_completion_candidates(session, co, worker, False)
  assert [(c["id"], c["source_ref"]["id"]) for c in candidates] == [(str(imported), "src-imported")], "only the imported draft is a candidate, with its source"

  event: dict[str, Any] = {
    "event_id": str(uuid4()),
    "company_id": str(co),
    "aggregate_id": str(imported),
    "correlation_id": str(worker),
    "event_type": "InvoiceRowsCompleted",
    "occurred_at": (await scalar(session, "SELECT now()")).isoformat(),
    "actor": {"type": "cron", "id": "complete-invoice-lines"},
    "payload": {
      "source": "complete-invoice-lines",
      "provider": "fortnox",
      "consent_id": str(consent),
      "rows": 2,
      "header_updated": False,
      "header_before": None,
      "header_after": None,
    },
  }
  rows = [
    {"sort_order": 1, "description": "Synthetic hours", "line_total": 800, "vat_rate": 25, "vat_amount": 200},
    {"sort_order": 2, "description": "Synthetic travel", "line_total": 200, "vat_rate": 25, "vat_amount": 50},
  ]
  r = await finish_invoice_completion(session, co, worker, imported, "written", rows, None, event)
  assert r["status"] == "written", "the draft got its rows"
  assert await scalar(session, "SELECT attempts FROM invoice_completion_entries WHERE company_id = :c AND invoice_id = :i", c=co, i=imported) == 0
  descriptions = await session.execute(text("SELECT description FROM invoice_items WHERE invoice_id = :i ORDER BY sort_order"), {"i": imported})
  assert [d[0] for d in descriptions] == ["Synthetic hours", "Synthetic travel"], "rows in the source order"
  assert await scalar(session, "SELECT status = 'draft' AND total = 1250 FROM invoices WHERE id = :i", i=imported), "status and total are never written"
  assert await queue.load_invoice_completion_candidates(session, co, worker, False) == [], "a completed draft leaves the candidates"
  assert await items_of(session, written) == 1, "the draft with rows is untouched"
  assert await items_of(session, in_app) == 0 and await items_of(session, empty_only) == 0, "empty drafts stay empty"


async def test_invoice_completion_recovery_script(session: AsyncSession) -> None:
  """blocks only the failed revision, resumes saved work and fences reconnect/retry races"""
  u = await insert_user(session)
  co = await insert_company(session, u, name="Synthetic recovery")
  healthy = await insert_company(session, u, name="Synthetic healthy")
  await insert_company_member(session, co, u)
  await insert_company_member(session, healthy, u)
  customer = await insert_customer(session, u, co)
  healthy_customer = await insert_customer(session, u, healthy, "Synthetic healthy customer")
  consent = await insert_consent(session, co, "synthetic-account")
  healthy_consent = await insert_consent(session, healthy, "synthetic-healthy", name="Synthetic healthy")
  await run(
    session,
    """
    INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token, token_expires_at) VALUES
      (:c, 'fortnox', 'synthetic-old', 'synthetic-refresh', now() - interval '1 hour'),
      (:h, 'fortnox', 'synthetic-healthy', 'synthetic-refresh', now() + interval '1 hour')
    """,
    c=consent,
    h=healthy_consent,
  )
  await insert_invoice(session, u, co, customer, "recovery-source", subtotal=100, vat=25, total=125)
  # This invoice only establishes eligibility; it never writes to the ledger.
  await insert_invoice(session, u, healthy, healthy_customer, "healthy-source", subtotal=100, vat=25, total=125)

  async def revision_now() -> UUID:
    return await scalar(session, "SELECT credential_revision FROM provider_consent_tokens WHERE consent_id = :c", c=consent)

  await queue.enqueue_invoice_completion_work(session)
  skip = await excluded(session, co)
  worker = uuid4()
  w = await queue.claim_invoice_completion_work(session, worker, skip)
  assert w is not None
  scan = w["scan_id"]
  revision = old_revision = await revision_now()
  assert await queue.block_invoice_completion_work(session, co, worker, consent, revision, "PROVIDER_AUTH_EXPIRED"), "record definitive failure"
  assert (await queue.invoice_completion_block_status(session, co) or {}).get("reason") == "PROVIDER_AUTH_EXPIRED", "block is visible"
  assert await queue.claim_invoice_completion_work(session, uuid4(), skip) is None, "later scheduled runs skip the blocked connection"
  await queue.enqueue_invoice_completion_work(session)
  assert await scalar(session, "SELECT block_reason FROM invoice_completion_work WHERE company_id = :c", c=co) == "PROVIDER_AUTH_EXPIRED", (
    "enqueue does not clear blocks"
  )

  # Failure first, successful refresh/reconnect second.
  await run(
    session,
    "UPDATE provider_consent_tokens SET access_token = 'synthetic-new', refresh_token = 'synthetic-new-refresh', token_expires_at = now() + interval '1 hour' WHERE consent_id = :c",
    c=consent,
  )
  revision = await revision_now()
  assert revision != old_revision, "replacement credentials have a new revision"
  assert await queue.invoice_completion_block_status(session, co) is None, "success removes the obsolete authorization block"
  old_worker, worker = worker, uuid4()
  w = await queue.claim_invoice_completion_work(session, worker, skip)
  assert w is not None and w["company_id"] == co and w["scan_id"] == scan, "resume the same saved discovery"
  assert not await queue.block_invoice_completion_work(session, co, old_worker, consent, old_revision, "PROVIDER_AUTH_EXPIRED"), (
    "late old failure cannot overwrite reconnect"
  )
  assert not await queue.block_invoice_completion_work(session, co, worker, consent, old_revision, "PROVIDER_AUTH_EXPIRED"), (
    "revision mismatch cannot block even a current worker"
  )

  assert await queue.block_invoice_completion_work(session, co, worker, consent, revision, "PROVIDER_LICENSE_MISSING")
  block = await scalar(session, "SELECT block_id FROM invoice_completion_work WHERE company_id = :c", c=co)
  await run(session, "UPDATE provider_consent_tokens SET access_token = 'synthetic-rotated' WHERE consent_id = :c", c=consent)
  assert (await queue.invoice_completion_block_status(session, co) or {}).get("reason") == "PROVIDER_LICENSE_MISSING", (
    "ordinary token rotation does not restore a licence"
  )
  delayed_invoice = await insert_invoice(session, u, co, customer, "unrelated-delayed-source", subtotal=100, vat=25, total=125)
  await run(
    session,
    "INSERT INTO invoice_completion_entries (company_id, invoice_id, scan_id, outcome, next_attempt_at) VALUES (:c, :i, gen_random_uuid(), 'failed', now() + interval '2 hours')",
    c=co,
    i=delayed_invoice,
  )
  assert not await queue.retry_invoice_completion_work(session, healthy, consent, block), "company boundary"
  assert not await queue.retry_invoice_completion_work(session, co, consent, uuid4()), "stale screen cannot clear a newer block"
  assert await queue.retry_invoice_completion_work(session, co, consent, block), "explicit retry clears licence block"
  assert await scalar(session, "SELECT next_attempt_at > now() + interval '1 hour' FROM invoice_completion_entries WHERE invoice_id = :i", i=delayed_invoice), (
    "retrying this block preserves unrelated per-invoice retry delays"
  )
  assert not await queue.retry_invoice_completion_work(session, co, consent, block), "retry is consumed once"
  old_worker, worker = worker, uuid4()
  w = await queue.claim_invoice_completion_work(session, worker, skip)
  assert w is not None and w["company_id"] == co and w["scan_id"] == scan, "licence retry keeps progress"
  revision = await revision_now()
  assert not await queue.block_invoice_completion_work(session, co, old_worker, consent, revision, "PROVIDER_LICENSE_MISSING"), (
    "old attempt cannot reblock a retry with unchanged credentials"
  )

  await queue.release_invoice_completion_work(session, co, worker, 7200)
  assert await queue.claim_invoice_completion_work(session, uuid4(), skip) is None, "temporary retry respects its delay"
  await run(session, "UPDATE invoice_completion_work SET next_attempt_at = now() WHERE company_id = :c", c=co)
  worker = uuid4()
  assert await queue.claim_invoice_completion_work(session, worker, skip) is not None
  assert await queue.block_invoice_completion_work(session, co, worker, consent, revision, "PROVIDER_RESOURCE_FORBIDDEN")
  w = await queue.claim_invoice_completion_work(session, uuid4(), await excluded(session, co, healthy))
  assert w is not None and w["company_id"] == healthy, "a blocked company does not prevent healthy work"

  renewed = uuid4()
  await run(
    session,
    "INSERT INTO provider_consents (id, company_id, name, status, provider, org_number, created_at) VALUES (:id, :c, 'Synthetic renewed', 1, 'fortnox', 'synthetic-account', clock_timestamp() + interval '1 second')",
    id=renewed,
    c=co,
  )
  await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'fortnox', 'synthetic-renewed')", id=renewed)
  w = await queue.claim_invoice_completion_work(session, uuid4(), await excluded(session, co))
  assert w is not None and w["company_id"] == co and w["consent_id"] == renewed and w["scan_id"] == scan, (
    "a replacement consent for the same account resumes saved work"
  )
  assert w["block_reason"] is None, "old consent block cannot exclude a new consent"


@pytest.mark.needs_stub("api.migration_providers.service.provider_migration_counts")
async def test_provider_migration_credit_note_counts_script(session: AsyncSession) -> None:
  """counts a referenced but unresolved credit note as unlinked, reports the paired ones, and keeps company RLS"""
  u = await insert_user(session)
  company = await insert_company(session, u, name="Credit note counts")
  await insert_company_member(session, company, u)
  consent = uuid4()
  await run(
    session,
    "INSERT INTO provider_consents (id, company_id, name, provider, org_number) VALUES (:id, :c, 'Credit note counts', 'fortnox', '556000-0000')",
    id=consent,
    c=company,
  )
  await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'fortnox', 'not-a-real-token')", id=consent)
  await run(
    session,
    "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status) VALUES (:c, :u, 'test.se', md5(CAST(:c AS text)), 4, 'completed')",
    c=company,
    u=u,
  )
  worker = uuid4()

  job = await migration.create_provider_migration_job(session, company, u, consent, ["salesInvoices"], None)
  job = await migration.claim_provider_migration_job(session, worker, job["id"])
  await migration.save_provider_migration_page(
    session,
    job["id"],
    worker,
    job["attempt"],
    "salesInvoices",
    1,
    [{"source_id": s, "payload": "cipher", "payload_hash": "hash"} for s in ("1038", "1043", "1044", "1045")],
    None,
  )

  async def chunk(source_id: str) -> UUID:
    return await scalar(session, "SELECT id FROM migration_job_chunks WHERE job_id = :j AND source_id = :s", j=job["id"], s=source_id)

  original, linked, unresolved, noref = (await chunk(s) for s in ("1038", "1043", "1044", "1045"))
  base: dict[str, Any] = {
    "id": str(original),
    "party_source_id": "12",
    "party": {"name": "Kund AB"},
    "row": {
      "invoice_number": "1038",
      "document_type": "invoice",
      "invoice_date": "2026-03-01",
      "due_date": "2026-03-31",
      "currency": "SEK",
      "subtotal": 1000,
      "subtotal_sek": 1000,
      "vat_amount": 250,
      "vat_amount_sek": 250,
      "total": 1250,
      "total_sek": 1250,
      "vat_treatment": "standard_25",
      "vat_rate": 25,
      "status": "paid",
      "paid_amount": 1250,
      "remaining_amount": 0,
    },
    "items": [
      {
        "sort_order": 1,
        "description": "Konsulttimmar",
        "quantity": 2,
        "unit_price": 500,
        "line_total": 1000,
        "vat_rate": 25,
        "vat_amount": 250,
        "line_type": "product",
      }
    ],
    "link": {"kind": "customer", "invoiceDate": "2026-03-01", "totalSek": 1250, "invoiceNumber": "1038", "creditedInvoiceRef": None},
    "warnings": {"fxUnresolved": False, "vatUnresolved": False, "creditNoteUnlinked": False},
  }
  # A kreditfaktura as the importer writes it: reversed amounts, terminal status, nothing collected. Each one credits
  # half of the original, the partial credit ML 17 kap 22-23 SS permits.
  credit: dict[str, Any] = {
    **base,
    "row": {
      **base["row"],
      "invoice_date": "2026-03-10",
      "due_date": "2026-04-09",
      "subtotal": -500,
      "subtotal_sek": -500,
      "vat_amount": -125,
      "vat_amount_sek": -125,
      "total": -625,
      "total_sek": -625,
      "status": "credited",
      "paid_amount": 0,
    },
    "items": [
      {
        "sort_order": 1,
        "description": "Konsulttimmar",
        "quantity": -1,
        "unit_price": 500,
        "line_total": -500,
        "vat_rate": 25,
        "vat_amount": -125,
        "line_type": "product",
      }
    ],
  }

  def credit_note(chunk_id: UUID, number: str, ref: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
    link = {**base["link"], "invoiceNumber": number, "totalSek": -625, **({"creditedInvoiceRef": ref} if ref is not None else {})}
    return {**credit, "id": str(chunk_id), "row": {**credit["row"], "invoice_number": number}, "link": link, **extra}

  await migration.commit_provider_migration_records(
    session,
    job["id"],
    worker,
    job["attempt"],
    [
      base,
      # names an invoice this job imports
      credit_note(linked, "1043", {"id": "1038", "invoiceNumber": "1038"}),
      # names an invoice that is not among the imported ones
      credit_note(unresolved, "1044", {"id": "977", "invoiceNumber": "977"}),
      # the provider sent no reference: flagged at import
      credit_note(noref, "1045", None, warnings={**base["warnings"], "creditNoteUnlinked": True}),
    ],
  )
  assert await scalar(session, "SELECT count(*) FROM migration_job_chunks WHERE job_id = :j AND state = 'imported'", j=job["id"]) == 4, (
    "fixture invoices were not imported"
  )

  async def counts() -> tuple[int, int]:
    row = await migration.provider_migration_counts(session, job["id"])
    assert row is not None
    return row["credit_notes_unlinked"], row["credit_notes_linked"]

  # Before the link phase a referenced credit note is not unlinked, it is not yet paired: only the reference-less one counts.
  assert await counts() == (1, 0)

  # The link phase: the worker pairs what it can resolve (pairMigratedCreditNotes), then commits the follow-up.
  await migration.advance_provider_migration_job(session, job["id"], worker, job["attempt"])
  original_row = await scalar(session, "SELECT target_id FROM migration_job_chunks WHERE id = :id", id=original)
  linked_row = await scalar(session, "SELECT target_id FROM migration_job_chunks WHERE id = :id", id=linked)
  await run(
    session,
    "UPDATE invoices SET credited_invoice_id = :o WHERE id = :l AND company_id = :c AND credited_invoice_id IS NULL",
    o=original_row,
    l=linked_row,
    c=company,
  )
  await migration.commit_provider_migration_followup(
    session, job["id"], worker, job["attempt"], [{"id": str(x)} for x in (original, linked, unresolved, noref)]
  )
  assert await scalar(session, "SELECT count(*) FROM migration_job_chunks WHERE job_id = :j AND state = 'done'", j=job["id"]) == 4, (
    "link phase did not complete the sales invoices"
  )

  # The referenced credit note whose original was never imported is now counted beside the reference-less one; the
  # paired one is reported linked.
  assert await counts() == (2, 1)

  # The count follows the row. Pairing the second half by hand moves it across.
  pair = "UPDATE invoices SET credited_invoice_id = :o WHERE id = (SELECT target_id FROM migration_job_chunks WHERE id = :chunk) AND company_id = :c"
  await run(session, pair, o=original_row, chunk=unresolved, c=company)
  assert await counts() == (1, 2)

  # A third half would over-credit the original. The schema refuses the pair (enforce_credit_note_total_within_original),
  # the worker leaves the row unpaired on that verdict, and the count keeps saying so.
  async with refused(session) as refusal:
    await run(session, pair, o=original_row, chunk=noref, c=company)
  assert refusal.sqlstate == "23514"
  assert await counts() == (1, 2)

  # The member reads the same counts as the worker.
  async with as_user(session, u):
    assert await counts() == (1, 2)
