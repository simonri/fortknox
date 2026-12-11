# ruff: noqa: E501 (the statements are kept on single lines, as the TS suite's SQL wrote them)
"""Port of tests/pg/bokio-supplier-completion.pg.test.ts (1 case), which ran tests/pg/sql/bokio-supplier-completion.sql:
"completes Bokio evidence atomically, preserves edits, resumes safely and isolates tenants".

The script drives three owners' RPCs:
- claim_bokio_supplier_completion (parties): ported here as api.parties.bokio_completion. The lease rules the script
  asserts on it are pinned by TestClaimBokioSupplierCompletion, which runs now.
- complete_bokio_supplier_invoice (purchasing) and the provider-migration job RPCs (import_export): PortStubs, so the
  whole script is TestBokioSupplierCompletionScript, marked needs_stub, and runs once those modules land.

The script switched roles with `SET LOCAL ROLE authenticated` / `service_role`. Here "authenticated as u" is
`as_user(u)` (app.user_id) and the service role is the user-less server path. Its `BEGIN ... EXCEPTION` blocks are
savepoints: `rejects` runs each refused call in one. Dropped from the script: the closing
`has_function_privilege('anon', ...)` assertion (no roles or grants, PLAN 4.1 step 4), and the "foreign queue/receipts
visible" raw reads, which asserted the bokio_supplier_*_read policies: both models are CompanyScoped, so their company
scope is the generic one pinned by tests/tenancy/test_cross_tenant.py.
"""

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.migration_providers import service as migration
from api.parties.bokio_completion import BokioCompletionError, claim_bokio_supplier_completion
from api.supplier_invoices.service import complete_bokio_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_company, insert_company_member, insert_draft_journal_entry, insert_lines, insert_user, post
from api.tests.port_manifest import pending_repin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACCOUNT_KEY = "5560000000"


@dataclass(frozen=True, slots=True)
class Bokio:
  user_id: UUID
  outsider: UUID
  company_id: UUID
  consent_id: UUID


async def value(session: AsyncSession, sql: str, **params: Any) -> Any:
  return (await session.execute(text(sql), params)).scalar_one_or_none()


@pytest_asyncio.fixture
async def bokio(session: AsyncSession) -> Bokio:
  """The script's company: an owner, a cash-method company and an active Bokio consent with a token."""
  u = await insert_user(session)
  outsider = await insert_user(session)
  company = await insert_company(session, u, name="Bokio test")
  await insert_company_member(session, company, u, "owner")
  await session.execute(text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, 'cash')"), {"u": u, "c": company})
  consent = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, provider, org_number, status) VALUES (:id, :c, 'Bokio test', 'bokio', '556000-0000', 1)"),
    {"id": consent, "c": company},
  )
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'bokio', 'not-a-real-token')"), {"id": consent}
  )
  return Bokio(u, outsider, company, consent)


async def rejects(session: AsyncSession, call: Awaitable[Any], *codes: str) -> BaseException:
  """A refused RPC call, in a savepoint as the script's BEGIN ... EXCEPTION block; its message is one of `codes`."""
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await call
  if codes:
    assert str(raised.value) in codes
  return raised.value


async def work(session: AsyncSession, company_id: UUID) -> Any:
  return (
    await session.execute(
      text("SELECT user_id, consent_id, account_key, run_id, lease_until FROM bokio_supplier_completion_work WHERE company_id = :c"), {"c": company_id}
    )
  ).one_or_none()


class TestClaimBokioSupplierCompletion:
  async def test_a_plain_claim_never_enrolls_a_company(self, session: AsyncSession, bokio: Bokio) -> None:
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4()) == {"claimed": False}
    assert await work(session, bokio.company_id) is None

  async def test_an_explicit_start_enrolls_the_company_and_takes_the_lease(self, session: AsyncSession, bokio: Bokio) -> None:
    run = uuid4()
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, run, True) == {"claimed": True, "account_key": ACCOUNT_KEY}
    row = await work(session, bokio.company_id)
    # The service path enrolls under the company's owner; the account key is the consent's org number, alphanumerics only.
    assert (row.user_id, row.consent_id, row.account_key, row.run_id) == (bokio.user_id, bokio.consent_id, ACCOUNT_KEY, run)
    assert row.lease_until is not None

  async def test_an_active_lease_is_not_stolen(self, session: AsyncSession, bokio: Bokio) -> None:
    run = uuid4()
    await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, run, True)
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True) == {"claimed": False}
    assert (await work(session, bokio.company_id)).run_id == run

  async def test_a_released_lease_lets_the_continuation_claim(self, session: AsyncSession, bokio: Bokio) -> None:
    run, other_run = uuid4(), uuid4()
    await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, run, True)
    # Only the run holding the lease releases it.
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, other_run, False, True) == {"released": False}
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, run, False, True) == {"released": True}
    released = await work(session, bokio.company_id)
    assert (released.run_id, released.lease_until) == (None, None)
    assert await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, other_run) == {"claimed": True, "account_key": ACCOUNT_KEY}
    assert (await work(session, bokio.company_id)).run_id == other_run

  async def test_a_changed_source_identity_is_refused(self, session: AsyncSession, bokio: Bokio) -> None:
    await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True)
    await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), False, True)
    await session.execute(text("UPDATE provider_consents SET org_number = '556000-0001' WHERE id = :id"), {"id": bokio.consent_id})
    error = await rejects(session, claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4()), "MIGRATION_SOURCE_IDENTITY_CHANGED")
    assert getattr(error, "sqlstate", None) == "P0001"

  async def test_a_consent_that_is_not_the_companys_active_bokio_consent_is_refused(self, session: AsyncSession, bokio: Bokio) -> None:
    await rejects(session, claim_bokio_supplier_completion(session, bokio.company_id, uuid4(), uuid4(), True), "BOKIO_CONSENT_NOT_FOUND")
    await session.execute(text("UPDATE provider_consents SET status = 2 WHERE id = :id"), {"id": bokio.consent_id})
    await rejects(session, claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True), "BOKIO_CONSENT_NOT_FOUND")
    assert await work(session, bokio.company_id) is None

  async def test_a_signed_in_member_claims_under_their_own_identity_and_an_outsider_or_viewer_is_forbidden(self, session: AsyncSession, bokio: Bokio) -> None:
    async with as_user(session, bokio.outsider):
      error = await rejects(session, claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True), "FORBIDDEN")
    assert isinstance(error, BokioCompletionError) and error.sqlstate == "42501"
    await insert_company_member(session, bokio.company_id, bokio.outsider, "viewer")
    async with as_user(session, bokio.outsider):
      await rejects(session, claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True), "FORBIDDEN")
    member = await insert_user(session)
    await insert_company_member(session, bokio.company_id, member, "member")
    async with as_user(session, member):
      claimed = await claim_bokio_supplier_completion(session, bokio.company_id, bokio.consent_id, uuid4(), True)
    assert claimed == {"claimed": True, "account_key": ACCOUNT_KEY}
    assert (await work(session, bokio.company_id)).user_id == member


async def snapshot(session: AsyncSession, invoice_id: UUID) -> dict[str, Any]:
  row = (await session.execute(text("SELECT updated_at, total, supplier_id FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})).one()
  return {"updated_at": row.updated_at.isoformat(), "total": row.total, "supplier_id": str(row.supplier_id)}


async def posted_entry(session: AsyncSession, s: Seeded, *, voucher_number: int, entry_date: date, description: str, source_number: int) -> UUID:
  """The script's fixture lifecycle: draft, balanced lines, posted. No enforcement trigger is disabled."""
  entry = await insert_draft_journal_entry(session, s, voucher_number=voucher_number, entry_date=entry_date, description=description)
  await session.execute(
    text("UPDATE journal_entries SET source_voucher_series = 'V', source_voucher_number = :n WHERE id = :id"), {"n": source_number, "id": entry}
  )
  await insert_lines(session, entry, (Line("4000", debit_amount=1000), Line("2641", debit_amount=250), Line("1930", credit_amount=1250)))
  await post(session, entry)
  return entry


@pytest.mark.needs_stub("api.supplier_invoices.service.complete_bokio_supplier_invoice")
class TestBokioSupplierCompletionScript:
  async def test_completes_bokio_evidence_atomically_preserves_edits_resumes_safely_and_isolates_tenants(self, session: AsyncSession, bokio: Bokio) -> None:
    from api.common.bokio_uploads import record_bokio_upload

    u, outsider, company, consent = bokio.user_id, bokio.outsider, bokio.company_id, bokio.consent_id
    supplier, invoice, second_invoice, fiscal = uuid4(), uuid4(), uuid4(), uuid4()
    run, other_run, doc, worker = uuid4(), uuid4(), uuid4(), uuid4()
    await session.execute(
      text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type) VALUES (:id, :u, :c, 'Supplier', 'swedish_business')"),
      {"id": supplier, "u": u, "c": company},
    )
    await session.execute(
      text("""INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                status, currency, subtotal, subtotal_sek, vat_amount, vat_amount_sek, total, total_sek, paid_amount, remaining_amount, vat_treatment, paid_at, created_at)
              VALUES (:id, :u, :c, :s, 1, '1001', '2026-01-02', '2026-02-02', '2026-01-02', 'paid', 'SEK', 1250, 1250, 0, 0, 1250, 1250, 1250, 0, 'standard_25',
                '2026-01-02T00:00:00Z', '2026-08-01T00:00:00Z')"""),
      {"id": invoice, "u": u, "c": company, "s": supplier},
    )
    await session.execute(
      text(
        "INSERT INTO fiscal_periods (id, user_id, company_id, name, period_start, period_end, is_closed) VALUES (:id, :u, :c, '2026', '2026-01-01', '2026-12-31', false)"
      ),
      {"id": fiscal, "u": u, "c": company},
    )
    s = Seeded(u, company, fiscal)
    entry = await posted_entry(session, s, voucher_number=1, entry_date=date(2026, 2, 3), description="Bokio test", source_number=7)
    ledger = "SELECT jsonb_agg(to_jsonb(l) ORDER BY l.sort_order) FROM journal_entry_lines l WHERE journal_entry_id = :e"
    before_ledger = await value(session, ledger, e=entry)
    await session.execute(
      text("""INSERT INTO document_attachments (id, company_id, user_id, uploaded_by, storage_path, file_name, sha256_hash, mime_type, upload_source, journal_entry_id)
              VALUES (:id, :c, :u, :u, 'test/bokio.pdf', 'test.pdf', repeat('a', 64), 'application/pdf', 'api', :e)"""),
      {"id": doc, "c": company, "u": u, "e": entry},
    )
    source: dict[str, Any] = {
      "id": "source-1",
      "supplier_id": str(supplier),
      "invoice_number": "1001",
      "invoice_date": "2026-01-02",
      "total": 1250,
      "currency": "SEK",
      "is_credit_note": False,
      "remaining_amount": 0,
      "vat_source": "voucher",
      "voucher": {"series": "V", "number": 7, "date": "2026-02-03"},
      "upload_ids": ["upload-a", "upload-b"],
    }
    item = {
      "sort_order": 0,
      "description": "Purchase",
      "quantity": 1,
      "unit": "st",
      "unit_price": 1000,
      "line_total": 1000,
      "vat_rate": 0.25,
      "vat_amount": 250,
      "account_number": "4000",
    }
    plan: dict[str, Any] = {
      "header": {"subtotal": 1000, "vat_amount": 250},
      "items": [item],
      "voucher_id": str(entry),
      "voucher_kind": "cash_purchase",
      "clear_fabricated_date": True,
    }
    expected = await snapshot(session, invoice)

    def complete(invoice_id: UUID | None, run_id: UUID, src: Any, exp: dict[str, Any] | None, p: dict[str, Any], dry_run: bool) -> Awaitable[dict[str, Any]]:
      return complete_bokio_supplier_invoice(session, company, consent, invoice_id, run_id, src, exp, p, dry_run)

    async def count(sql: str, **params: Any) -> int:
      return int(await value(session, sql, **params))

    # Import mode is an authorized provenance follow-up, not a way to submit header, item or date repairs without the
    # completion lease.
    async with as_user(session, u, company):
      for k in ("header", "items", "clear_fabricated_date"):
        await rejects(session, complete(invoice, run, source, expected, {"origin": "import", k: plan[k]}, False), "BOKIO_IMPORT_PLAN_INVALID")
      await rejects(session, complete(invoice, run, source, expected, plan, False), "BOKIO_COMPLETION_LEASE_LOST")
      await rejects(session, complete(invoice, run, source, expected, {"origin": "import"}, False), "BOKIO_IMPORT_NOT_FRESH")
    assert await count("SELECT count(*) FROM migration_source_records WHERE target_id = :i", i=invoice) == 0, "rejected import wrote provenance"
    assert await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice) == 0, "rejected import wrote history"
    assert await count("SELECT count(*) FROM bokio_supplier_completion_work WHERE company_id = :c", c=company) == 0, "rejected import enrolled a company"

    # The service role from here.
    result = await claim_bokio_supplier_completion(session, company, consent, run)
    assert result["claimed"] is False, "deployment implicitly enrolled a company"
    result = await complete(invoice, run, source, expected, plan, True)
    assert result["changed"] is True and result["rows"] == 1, "preview missed eligible fields"
    assert await value(session, "SELECT subtotal = 1250 AND paid_at = '2026-01-02T00:00:00Z' FROM supplier_invoices WHERE id = :i", i=invoice), (
      "preview wrote header"
    )
    assert await count("SELECT count(*) FROM supplier_invoice_payments WHERE supplier_invoice_id = :i", i=invoice) == 0, "preview wrote payment"
    assert await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice) == 0, "preview wrote history"
    assert await count("SELECT count(*) FROM migration_source_records WHERE target_id = :i", i=invoice) == 0, "preview wrote source mapping"
    await rejects(session, complete(invoice, run, source, expected, plan, False), "BOKIO_COMPLETION_LEASE_LOST")
    assert (await claim_bokio_supplier_completion(session, company, consent, run, True))["claimed"] is True, "explicit enrollment failed"
    assert (await claim_bokio_supplier_completion(session, company, consent, other_run, True))["claimed"] is False, "active lease stolen"
    for k in ("description", "quantity", "unit_price", "line_total", "vat_amount", "vat_rate", "account_number", "sort_order"):
      malformed = {**plan, "items": [{**item, k: None}]}
      await rejects(session, complete(invoice, run, source, expected, malformed, False), "BOKIO_ROWS_INVALID", "BOKIO_ROWS_MISMATCH")
    assert await count("SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice) == 0, "failed transaction left rows"
    assert await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice) == 0, "failed transaction left history"
    without_vat_source = {k: v for k, v in source.items() if k != "vat_source"}
    await rejects(session, complete(invoice, run, without_vat_source, expected, plan, False), "BOKIO_VAT_NOT_CORROBORATED")
    result = await complete(invoice, run, source, {**expected, "total": 1251}, plan, False)
    assert result["outcome"] == "concurrent_change", "concurrent edit was overwritten"
    result = await complete(invoice, run, source, expected, plan, False)
    assert result["changed"] is True, "completion did not write"
    assert await value(
      session,
      """SELECT subtotal = 1000 AND vat_amount = 250 AND total = 1250 AND status = 'paid' AND registration_journal_entry_id IS NULL
                AND paid_at = '2026-02-03T12:00:00Z' AND document_id IS NULL FROM supplier_invoices WHERE id = :i""",
      i=invoice,
    ), "header or paid date incorrect"
    assert await count("SELECT count(*) FROM supplier_invoice_payments WHERE supplier_invoice_id = :i AND payment_date = '2026-02-03'", i=invoice) == 1, (
      "payment date not from voucher"
    )
    if "function:complete_bokio_supplier_invoice" not in pending_repin("db_objects"):
      assert await value(session, "SELECT link_basis = 'import_carried_over' FROM supplier_invoice_payments WHERE supplier_invoice_id = :i", i=invoice), (
        "payment row claims a person chose an imported pair"
      )
    assert await count("SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice) == 1, "rows missing"
    completed = "SELECT count(*) FROM processing_history WHERE aggregate_id = :i AND event_type = 'SupplierInvoiceCompleted'"
    assert await count(completed, i=invoice) == 1, "completion event missing"
    repeated = await complete(invoice, run, source, expected, plan, False)
    assert repeated == result, "lost acknowledgement did not return saved receipt"
    assert await count("SELECT count(*) FROM supplier_invoice_items WHERE supplier_invoice_id = :i", i=invoice) == 1, "retry duplicated rows"
    assert await count(completed, i=invoice) == 1, "retry duplicated event"
    repeated = await complete(None, uuid4(), [{"invoice_id": str(invoice), "source": source}], None, {"origin": "import"}, False)
    assert len(repeated["receipts"]) == 1, "wizard batch did not retain source provenance"
    assert await count(completed, i=invoice) == 1, "wizard replay duplicated history"
    await record_bokio_upload(session, company, consent, "upload-a", doc)
    assert await value(session, "SELECT document_id IS NULL FROM supplier_invoices WHERE id = :i", i=invoice), "partial uploads chose a primary document"
    await record_bokio_upload(session, company, consent, "upload-b", doc)
    assert await value(session, "SELECT document_id = :d FROM supplier_invoices WHERE id = :i", i=invoice, d=doc), "unique resolved document was not linked"
    n = await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice)
    await record_bokio_upload(session, company, consent, "upload-b", doc)
    assert await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice) == n, "upload retry duplicated history"
    assert await value(session, ledger, e=entry) == before_ledger, "completion changed journal lines"
    assert await value(session, "SELECT status = 'posted' FROM journal_entries WHERE id = :e", e=entry), "completion changed journal status"
    await claim_bokio_supplier_completion(session, company, consent, run, False, True)
    assert (await claim_bokio_supplier_completion(session, company, consent, other_run))["claimed"] is True, "continuation could not acquire lease"
    expected = await snapshot(session, invoice)
    result = await complete(invoice, other_run, source, expected, plan, False)
    assert result["changed"] is False, "second run overwrote populated values"
    assert await count("SELECT count(*) FROM processing_history WHERE aggregate_id = :i", i=invoice) == n, "second run wrote another event"
    await rejects(session, complete(invoice, other_run, {**source, "supplier_id": str(outsider)}, expected, plan, True), "BOKIO_SOURCE_IDENTITY_MISMATCH")

    # The old fabricated signature is cleared independently of VAT/rows.
    await session.execute(
      text("""INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
                status, currency, subtotal, total, vat_amount, paid_amount, remaining_amount, paid_at, created_at)
              VALUES (:id, :u, :c, :s, 2, '1002', '2026-01-02', '2026-02-02', '2026-01-02', 'paid', 'SEK', 1250, 1250, 0, 1250, 0,
                '2026-01-02T00:00:00Z', '2026-08-01T00:00:00Z')"""),
      {"id": second_invoice, "u": u, "c": company, "s": supplier},
    )
    source2 = {**source, "id": "source-2", "invoice_number": "1002", "upload_ids": []}
    expected = await snapshot(session, second_invoice)
    await complete(second_invoice, other_run, source2, expected, {"clear_fabricated_date": True}, False)
    assert await value(session, "SELECT paid_at IS NULL AND status = 'paid' AND subtotal = 1250 FROM supplier_invoices WHERE id = :i", i=second_invoice), (
      "unknown date repair changed more than the fabricated date"
    )

    # The durable import follow-up must commit a settlement, never registration.
    entry2 = await posted_entry(session, s, voucher_number=2, entry_date=date(2026, 2, 4), description="Bokio new import", source_number=8)
    await session.execute(
      text(
        "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status) VALUES (:c, :u, 'test.se', md5(CAST(:c AS text)), 4, 'completed')"
      ),
      {"c": company, "u": u},
    )
    job = await migration.create_provider_migration_job(session, company, u, consent, ["supplierInvoices"], None)
    job = await migration.claim_provider_migration_job(session, worker, job["id"])
    await migration.save_provider_migration_page(
      session, job["id"], worker, job["attempt"], "supplierInvoices", 1, [{"source_id": "new-import", "payload": "cipher", "payload_hash": "hash"}], None
    )
    chunk_id = await value(session, "SELECT id FROM migration_job_chunks WHERE job_id = :j AND source_id = 'new-import'", j=job["id"])
    source2 = {**source, "id": "new-import", "invoice_number": "1003", "voucher": {"series": "V", "number": 8, "date": "2026-02-04"}, "upload_ids": []}
    row = {
      "supplier_invoice_number": "1003",
      "invoice_date": "2026-01-02",
      "due_date": "2026-02-02",
      "received_date": "2026-01-02",
      "status": "paid",
      "currency": "SEK",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "total_sek": 1250,
      "paid_amount": 1250,
      "remaining_amount": 0,
    }
    link = {"kind": "supplier", "invoiceDate": "2026-01-02", "sourceVoucher": source2["voucher"], "bokioSource": source2}
    await migration.commit_provider_migration_records(
      session,
      job["id"],
      worker,
      job["attempt"],
      [{"id": str(chunk_id), "party_source_id": "supplier-source", "party": {"name": "Supplier"}, "row": row, "items": [], "link": link}],
    )
    imported = await value(session, "SELECT target_id FROM migration_job_chunks WHERE id = :id", id=chunk_id)
    assert imported is not None, "durable supplier import failed"
    await migration.advance_provider_migration_job(session, job["id"], worker, job["attempt"])
    await migration.commit_provider_migration_followup(
      session,
      job["id"],
      worker,
      job["attempt"],
      [{"id": str(chunk_id), "journal_entry_id": str(entry2), "report": {"outcome": "linked", "linkType": "settlement"}}],
    )
    assert await value(session, "SELECT state = 'linked' FROM migration_job_chunks WHERE id = :id", id=chunk_id), "durable follow-up failed"
    assert await value(
      session, "SELECT registration_journal_entry_id IS NULL AND paid_at = '2026-02-04T12:00:00Z' FROM supplier_invoices WHERE id = :i", i=imported
    ), "durable follow-up wrote a false registration"
    assert await count("SELECT count(*) FROM supplier_invoice_payments WHERE supplier_invoice_id = :i AND journal_entry_id = :e", i=imported, e=entry2) == 1, (
      "durable follow-up missed payment evidence"
    )
    assert await count(completed, i=imported) == 1, "durable evidence provenance missing"

    # Tenant isolation: the outsider (a member of no company here) cannot write. The script's "foreign queue/receipts
    # visible" reads were the bokio_supplier_*_read policies (see the module docstring).
    async with as_user(session, outsider):
      for p in (plan, {"origin": "import"}):
        error = await rejects(session, complete(invoice, other_run, source, expected, p, p is plan))
        assert getattr(error, "sqlstate", None) == "42501", "foreign company write accepted"
