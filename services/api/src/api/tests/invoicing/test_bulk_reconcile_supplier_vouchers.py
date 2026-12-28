"""Port of src/lib/invoices/__tests__/bulk-reconcile-supplier-vouchers.test.ts (24 cases): the ORCHESTRATION of the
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
from api.invoices.bulk_reconcile_supplier_vouchers import cites_other_invoice, reconcile_supplier_invoice_vouchers, voucher_names_supplier
from api.invoices.voucher_matching import LinkOutcome
from api.models.user import User
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.invoicing.conftest import insert_draft_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


# The default description names the fixture supplier in full, as a 0.95 match must (voucher_names_supplier).
def cand(je: str, confidence: float = 0.95, amount: float = 1000, n: int = 1, *, on: str = "2026-02-01", desc: str = "Levbet Leverantör AB") -> dict[str, Any]:
  return {
    "journal_entry_id": je,
    "voucher_series": "A",
    "voucher_number": n,
    "entry_date": on,
    "description": desc,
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
  session: AsyncSession,
  company: UUID,
  user: User,
  *,
  total: int = 1000,
  remaining: int | None = None,
  is_credit: bool = False,
  due: str = "2026-02-01",
  invoice_date: str = "2026-01-15",
  supplier_name: str = "Leverantör AB",
  fortnox_number: str | None = None,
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
    invoice_date=date.fromisoformat(invoice_date),
    supplier_name=supplier_name,
    fortnox_number=fortnox_number,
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

  @pytest.mark.parametrize(
    ("confidence", "link_basis"),
    [
      pytest.param(0.99, "rule_ocr_reference", id="a reference hit whose amount settles the invoice"),
      pytest.param(0.95, "rule_counterparty", id="the exact amount with the supplier name"),
      pytest.param(0.989, "rule_counterparty", id="the same with the date bump, which stops below a reference hit"),
    ],
  )
  async def test_records_the_rule_that_chose_the_pair(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching, confidence: float, link_basis: str
  ) -> None:
    await inv(session, company, user, remaining=1000)
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, confidence, 1000)]]
    matching.link_queue = [ok_link(v1)]

    res = await run(session, company, user)

    assert [(c["link_basis"], c["registration_in_ledger"]) for c in matching.link_calls] == [(link_basis, True)]
    assert res["links"][0]["link_basis"] == link_basis

  async def test_a_dry_run_plans_the_rule_too_the_provider_migration_links_that_plan_later(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, remaining=1000)
    matching.find_queue = [[cand(str(uuid4()), 0.99, 1000)]]

    res = await run(session, company, user, dry_run=True)

    assert res["links"][0]["link_basis"] == "rule_ocr_reference"
    assert matching.link_calls == []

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


class TestVoucherDatedBeforeTheInvoice:
  """PH 241: a recurring supplier's earlier payment (same amount, same name) was auto-linked to a later invoice, before
  that invoice existed."""

  async def test_is_never_auto_linked_the_invoice_goes_to_review(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    i1 = await inv(session, company, user, invoice_date="2026-07-11", due="2026-07-30")
    matching.find_queue = [[cand(str(uuid4()), 0.95, on="2026-05-20")]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert (res["review"][0]["supplier_invoice_id"], res["review"][0]["reason"]) == (i1, "paid_before_invoice")
    assert matching.link_calls == []

  async def test_does_not_block_or_tie_with_a_payment_dated_after_the_invoice(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, invoice_date="2026-07-11", due="2026-07-30")
    v_aug = str(uuid4())
    matching.find_queue = [[cand(str(uuid4()), 0.95, on="2026-05-20"), cand(v_aug, 0.95, n=2, on="2026-08-10")]]
    matching.link_queue = [ok_link(v_aug)]

    res = await run(session, company, user)

    assert res["autoLinked"] == 1
    assert res["links"][0]["journal_entry_id"] == v_aug
    assert [c["journal_entry_id"] for c in matching.link_calls] == [v_aug]

  async def test_a_payment_on_the_invoice_date_itself_still_links(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    await inv(session, company, user, invoice_date="2026-02-01")
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, on="2026-02-01")]]
    matching.link_queue = [ok_link(v1)]

    assert (await run(session, company, user))["autoLinked"] == 1


class TestSupplierNamedOnlyInPart:
  """crm#1648: an exact amount with one word of the supplier's name (a town both suppliers carry) linked another
  supplier's payment to this invoice."""

  OTHER = "Levbet Färgservice i Örnäs AB (2247)"

  async def test_is_never_auto_linked_the_invoice_goes_to_review(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    i1 = await inv(session, company, user, total=968, supplier_name="Örnäs Byggteam AB")
    v_other = str(uuid4())
    matching.find_queue = [[cand(v_other, 0.95, 968, desc=self.OTHER)]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert (res["review"][0]["supplier_invoice_id"], res["review"][0]["reason"]) == (i1, "low_confidence")
    assert [c["journal_entry_id"] for c in res["review"][0]["candidates"]] == [v_other]
    assert matching.link_calls == []

  async def test_neither_in_a_dry_run_which_the_provider_migration_settles_from(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, total=968, supplier_name="Örnäs Byggteam AB")
    matching.find_queue = [[cand(str(uuid4()), 0.989, 968, desc=self.OTHER)]]

    res = await run(session, company, user, dry_run=True)

    assert res["links"] == []
    assert res["review"][0]["reason"] == "low_confidence"

  async def test_still_links_the_exact_amount_when_the_text_names_the_supplier_in_full(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, total=968, supplier_name="Örnäs Byggteam AB")
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, 0.95, 968, desc="Leverantörsbetalning ÖRNÄS BYGGTEAM")]]
    matching.link_queue = [ok_link(v1, 968)]

    res = await run(session, company, user)

    assert res["autoLinked"] == 1
    assert (res["links"][0]["journal_entry_id"], res["links"][0]["link_basis"]) == (v1, "rule_counterparty")

  async def test_leaves_a_reference_hit_alone_the_reference_not_the_name_identifies_the_invoice(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    await inv(session, company, user, total=968, supplier_name="Örnäs Byggteam AB")
    v1 = str(uuid4())
    matching.find_queue = [[cand(v1, 0.99, 968, desc="Bankgiro 123-4567 OCR 26535900")]]
    matching.link_queue = [ok_link(v1, 968)]

    res = await run(session, company, user)

    assert res["autoLinked"] == 1
    assert res["links"][0]["link_basis"] == "rule_ocr_reference"


@pytest.mark.parametrize(
  ("name", "description", "expected"),
  [
    pytest.param("Örnäs Byggteam AB", "Levbet ÖRNÄS BYGGTEAM AB (17)", True, id="every distinctive word, any case"),
    pytest.param("Sjöbygg Handelsbolag", "Betalning Sjöbygg", True, id="legal forms and short words are not required"),
    pytest.param("Nordkraft Energi AB (publ)", "Nordkraft Energi oktober", True, id="(publ) is a legal form too"),
    pytest.param("Berg-Bygg AB", "Levbet Berg-Bygg AB (3)", True, id="a hyphenated name, written with a hyphen"),
    pytest.param("Berg-Bygg AB", "Levbet Berg Bygg", True, id="a hyphenated name, written with a space"),
    pytest.param("Örnäs Byggteam AB", "Levbet Färgservice i Örnäs AB (2247)", False, id="one word of the name only"),
    pytest.param("Nordvik Installation AB", "Levbet Nordvik Bygg AB (6045)", False, id="the same trade, another company"),
    pytest.param("Leverantör AB", "Leverantörsbetalning", False, id="a word inside a longer word"),
    pytest.param("AB", "Levbet AB", False, id="a name of legal forms only"),
    pytest.param(None, "Levbet Leverantör AB", False, id="no name"),
    pytest.param("Leverantör AB", None, False, id="no text"),
  ],
)
async def test_voucher_names_supplier(name: str | None, description: str | None, expected: bool) -> None:
  assert voucher_names_supplier(name, description) is expected


class TestVoucherThatCitesAnotherInvoice:
  """PH 264: a recurring supplier's payment of an earlier invoice (same amount, same name, dated after the next invoice
  arrived) marked that next, unpaid invoice as paid."""

  async def test_is_never_auto_linked_the_invoice_goes_to_review(self, session: AsyncSession, company: UUID, user: User, matching: Matching) -> None:
    i1 = await inv(session, company, user, fortnox_number="493", invoice_date="2026-10-20", due="2026-11-19")
    matching.find_queue = [[cand(str(uuid4()), 0.95, on="2026-10-21", desc="Levbet Leverantör AB (487)")]]

    res = await run(session, company, user)

    assert (res["autoLinked"], res["ambiguous"]) == (0, 1)
    assert (res["review"][0]["supplier_invoice_id"], res["review"][0]["reason"]) == (i1, "names_other_invoice")
    assert matching.link_calls == []

  async def test_does_not_block_or_tie_with_the_voucher_that_cites_this_invoice(
    self, session: AsyncSession, company: UUID, user: User, matching: Matching
  ) -> None:
    i1 = await inv(session, company, user, fortnox_number="493", invoice_date="2026-10-20", due="2026-11-19")
    v_493 = str(uuid4())
    matching.find_queue = [
      [
        cand(str(uuid4()), 0.95, on="2026-10-21", desc="Levbet Leverantör AB (487)"),
        cand(v_493, 0.95, n=2, on="2026-11-18", desc="Levbet Leverantör AB (493)"),
      ]
    ]
    matching.link_queue = [ok_link(v_493)]

    res = await run(session, company, user)

    assert res["autoLinked"] == 1
    assert (res["links"][0]["supplier_invoice_id"], res["links"][0]["journal_entry_id"]) == (i1, v_493)

  async def test_decides_nothing_without_a_number_on_both_sides(self) -> None:
    assert cites_other_invoice({"description": "Levbet Leverantör AB (487)"}, {}) is False
    assert cites_other_invoice({"description": "Levbet Leverantör AB"}, {"fortnox_number": "493"}) is False
    assert cites_other_invoice({"description": "Levbet Leverantör AB (493)"}, {"fortnox_number": "493"}) is False
    assert cites_other_invoice({"description": "Levbet Leverantör AB (487)"}, {"fortnox_number": "493"}) is True
