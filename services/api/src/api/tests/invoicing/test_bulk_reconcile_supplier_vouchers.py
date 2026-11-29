"""Port of src/lib/invoices/__tests__/bulk-reconcile-supplier-vouchers.test.ts (11 cases): the ORCHESTRATION of the
bulk reconcile (confidence gating, near-tie margin, cross-invoice voucher exclusivity, consumed-voucher filtering).

As in the TS, the matcher and the link (supplier-voucher-matching.ts, invoicing.api.13) are fakes; the invoices and
the already-consumed payment rows the TS queued through fetchAllRows are real rows. The batch case's recorded
`.in('id')` / `.eq('journal_entry_id')` / `.limit(1)` filters become what the scoped pass can only reach through them:
another open payable outside the batch is never handed to the matcher, and the candidate's existing payment row is
found without the company-wide scan.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import supplier_voucher_matching
from api.invoices.bulk_reconcile_supplier_vouchers import reconcile_supplier_invoice_vouchers
from api.invoices.voucher_matching import LinkOutcome
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.conftest import insert_draft_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def cand(je: str, confidence: float = 0.95, amount: float = 1000, n: int = 1) -> dict[str, Any]:
  return {
    "journal_entry_id": je,
    "voucher_series": "A",
    "voucher_number": n,
    "entry_date": "2026-02-01",
    "description": "Leverantörsbetalning",
    "ap_debit_amount": amount,
    "settlement_side": "ap_debit",
    "currency": "SEK",
    "ap_line_currency": "SEK",
    "period_locked": False,
    "confidence": confidence,
    "match_reason": "test",
  }


def ok_link(je: str, payment_amount: float = 1000, status: str = "paid") -> LinkOutcome:
  return LinkOutcome(
    ok=True,
    result={
      "paymentId": "p1",
      "invoiceStatus": status,
      "paidAmount": 1000,
      "remainingAmount": 0,
      "paymentAmount": payment_amount,
      "journalEntryId": je,
      "reconciledTransactionId": None,
    },
  )


class Matching:
  """The vi.mock of ../supplier-voucher-matching: queued answers per call, every call recorded."""

  def __init__(self) -> None:
    self.find_queue: list[list[dict[str, Any]]] = []
    self.link_queue: list[LinkOutcome] = []
    self.find_calls: list[dict[str, Any]] = []
    self.link_calls: list[dict[str, Any]] = []

  async def find(self, session: AsyncSession, company_id: Any, invoice: dict[str, Any], **options: Any) -> list[dict[str, Any]]:
    self.find_calls.append({"company_id": company_id, "invoice": invoice, **options})
    return self.find_queue.pop(0)

  async def link(self, session: AsyncSession, user_id: Any, company_id: Any, **params: Any) -> LinkOutcome:
    self.link_calls.append({"user_id": user_id, "company_id": company_id, **params})
    return self.link_queue.pop(0)


@pytest.fixture
def matching(monkeypatch: pytest.MonkeyPatch) -> Matching:
  fake = Matching()
  monkeypatch.setattr(supplier_voucher_matching, "find_matching_vouchers_for_supplier_invoice", fake.find)
  monkeypatch.setattr(supplier_voucher_matching, "link_supplier_invoice_to_voucher", fake.link)
  return fake


async def inv(
  session: AsyncSession, company: UUID, user: User, *, total: int = 1000, remaining: int | None = None, is_credit: bool = False, due: str = "2026-02-01"
) -> str:
  invoice_id = await insert_supplier_invoice(
    session,
    company,
    user.id,
    status="overdue",
    total=total,
    remaining_amount=total if remaining is None else remaining,
    is_credit_note=is_credit,
    due_date=date.fromisoformat(due),
  )
  return str(invoice_id)


async def consumed_voucher(session: AsyncSession, company: UUID, user: User) -> str:
  """A posted-voucher stand-in already used as the payment of another supplier invoice."""
  other = await insert_supplier_invoice(session, company, user.id, status="paid", remaining_amount=0)
  entry = await insert_draft_entry(session, company, user.id)
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
      VALUES (:u, :c, :si, '2026-02-01', 1000, 'SEK', :je)
    """),
    {"u": user.id, "c": company, "si": other, "je": entry},
  )
  return str(entry)


async def run(session: AsyncSession, company: UUID, user: User, **options: Any) -> dict[str, Any]:
  return dict(await reconcile_supplier_invoice_vouchers(session, company_id=company, user_id=user.id, **options))


class TestReconcileSupplierInvoiceVouchers:
  async def test_auto_links_a_single_unambiguous_exact_match_and_marks_it_paid(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    i1 = await inv(session, company, user, remaining=1000)
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, 0.95, 1000)]]
    matching.link_queue = [ok_link(v1)]

    res = await run(session, company, user)

    assert (res["scanned"], res["autoLinked"], res["ambiguous"], res["unmatched"]) == (1, 1, 0, 0)
    assert len(res["links"]) == 1
    assert (res["links"][0]["journal_entry_id"], res["links"][0]["invoice_status"]) == (v1, "paid")
    assert len(matching.link_calls) == 1
    call = matching.link_calls[0]
    assert (call["user_id"], call["company_id"], call["supplier_invoice_id"], call["journal_entry_id"]) == (user.id, company, i1, v1)
    assert call["notes"] == "Auto-länkad vid avstämning (95% säkerhet): test"

  async def test_does_not_auto_link_a_below_threshold_amount_only_candidate(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    i1 = await inv(session, company, user)
    matching.find_queue = [[cand(str(uuid4()), 0.8, 1000)]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert (res["review"][0]["supplier_invoice_id"], res["review"][0]["reason"]) == (i1, "low_confidence")
    assert matching.link_calls == []

  async def test_does_not_auto_link_a_reference_hit_whose_amount_differs_from_the_invoice(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    i1 = await inv(session, company, user, total=3156, remaining=3156)
    matching.find_queue = [[cand(str(uuid4()), 0.9, 859)]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert (res["review"][0]["supplier_invoice_id"], res["review"][0]["reason"]) == (i1, "low_confidence")
    assert matching.link_calls == []

  async def test_does_not_auto_link_when_the_top_two_candidates_are_within_the_margin(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user)
    matching.find_queue = [[cand(str(uuid4()), 0.95, 1000), cand(str(uuid4()), 0.95, 1000, n=2)]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert res["review"][0]["reason"] == "multiple_candidates"
    assert matching.link_calls == []

  async def test_demotes_both_invoices_when_one_voucher_is_the_top_pick_for_two_of_them(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, remaining=1000)
    await inv(session, company, user, remaining=1000)
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, 0.95, 1000)], [cand(v1, 0.95, 1000)]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 2)
    assert all(r["reason"] == "voucher_contested" for r in res["review"])
    assert matching.link_calls == []

  async def test_excludes_a_voucher_already_consumed_as_a_payment_on_another_invoice(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    v1 = await consumed_voucher(session, company, user)
    await inv(session, company, user)
    matching.find_queue = [[cand(v1, 0.99, 1000)]]

    res = await run(session, company, user)

    assert (res["unmatched"], res["autoLinked"]) == (1, 0)
    assert matching.link_calls == []

  async def test_routes_a_candidate_whose_ap_debit_exceeds_the_remaining_to_review(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, total=1000, remaining=500)
    matching.find_queue = [[cand(str(uuid4()), 0.99, 1000)]]

    res = await run(session, company, user)

    assert res["autoLinked"] == 0
    assert res["review"][0]["reason"] == "amount_exceeds_remaining"
    assert matching.link_calls == []

  async def test_dry_run_produces_the_plan_without_writing(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    await inv(session, company, user, remaining=1000)
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, 0.95, 1000)]]

    res = await run(session, company, user, dry_run=True)

    assert res["autoLinked"] == 1
    assert (res["links"][0]["journal_entry_id"], res["links"][0]["invoice_status"]) == (v1, "paid")
    assert matching.link_calls == []

  async def test_skips_credit_notes_and_zero_remaining_invoices_entirely(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    # A legacy payable credit note: supplier_invoices_credit_note_not_payable is NOT VALID, so rows from before it
    # remain. The constraint is lifted for the insert only (inside the test's transaction) to write one.
    await session.execute(text("ALTER TABLE supplier_invoices DROP CONSTRAINT supplier_invoices_credit_note_not_payable"))
    await inv(session, company, user, is_credit=True)
    await session.execute(
      text("""
        ALTER TABLE supplier_invoices ADD CONSTRAINT supplier_invoices_credit_note_not_payable
          CHECK (NOT is_credit_note OR status <> ALL (ARRAY['registered', 'approved', 'overdue', 'paid', 'partially_paid'])) NOT VALID
      """)
    )
    await inv(session, company, user, remaining=0)

    res = await run(session, company, user)

    assert (res["scanned"], res["autoLinked"]) == (0, 0)
    assert matching.find_calls == []

  async def test_surfaces_an_rpc_rejection_as_review_rather_than_a_successful_link(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, remaining=1000)
    matching.find_queue = [[cand(str(uuid4()), 0.95, 1000)]]
    matching.link_queue = [LinkOutcome(ok=False, code="LINK_SI_VOUCHER_ALREADY_LINKED")]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert res["review"][0]["reason"] == "voucher_contested"


async def test_bounds_a_worker_batch_to_its_invoice_ids_and_candidate_payment_references(
  session: AsyncSession, company: UUID, user: User, matching: Matching, monkeypatch: pytest.MonkeyPatch
) -> None:
  consumed = await consumed_voucher(session, company, user)
  i1 = await inv(session, company, user)
  await inv(session, company, user)  # Open, but outside the batch.
  matching.find_queue = [[cand(consumed)]]

  statements: list[str] = []
  original = session.execute

  async def record(statement: Any, *args: Any, **kwargs: Any) -> Any:
    statements.append(str(statement))
    return await original(statement, *args, **kwargs)

  monkeypatch.setattr(session, "execute", record)
  result = await run(session, company, user, invoice_ids=[i1], dry_run=True)

  assert [call["invoice"]["id"] for call in matching.find_calls] == [i1]
  payment_reads = [s for s in statements if "FROM supplier_invoice_payments" in s]
  assert payment_reads
  assert all("journal_entry_id = CAST(:je AS uuid)" in s and "LIMIT 1" in s for s in payment_reads)
  assert result["links"] == []
  assert matching.link_calls == []
