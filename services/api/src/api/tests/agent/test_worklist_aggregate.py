"""Every worklist count in one answer. Ports of src/lib/worklist/__tests__/{aggregate (21), ai-task (the 4 listAiTasks cases),
inbox-companions (1)}.test.ts; as in the TS, the counts themselves are stand-ins."""

from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from api.agent.worklist import aggregate, categories, inbox_companions
from api.agent.worklist.aggregate import get_worklist_counts
from api.agent.worklist.ai_task import AI_TASK_ORDER, list_ai_tasks
from api.agent.worklist.types import WORKLIST_CATEGORIES
from api.settings import settings
from api.tests.agent.conftest import Calls
from api.tests.fixtures.pg import Seeded
from sqlalchemy.ext.asyncio import AsyncSession

COMPANY = str(uuid4())
SESSION: Any = object()
OVERDUE = {"count": 5, "remaining_sek": 12500, "unconverted_count": 0, "oldest_due_date": "2026-09-01", "oldest_days_overdue": 42}

# What each count answers unless a test says otherwise; 31 things to do in all.
ANSWERS: dict[str, Any] = {
  "count_unbooked_transactions": 4,
  "count_open_bank_rows": 9,
  "count_found_pairs": 1,
  "count_unbooked_skattekonto_rows": 7,
  "count_inbox_documents": 6,
  "count_suggested_matches": 2,
  "count_supplier_invoices_awaiting_approval": 1,
  "count_verifikat_missing_document": 3,
  "count_held_documents": 0,
  "count_unclassified_documents": 0,
  "count_document_field_reviews": 0,
  "count_missed_agreement_payments": 0,
  "count_arkiv_findings": 0,
  "get_overdue_invoices_due": OVERDUE,
  "count_deadlines_needing_action": 1,
  "count_pending_operations": 2,
  "count_reconciliation_due": 1,
  "count_expense_payouts_due": 2,
  "count_skattekonto_payment_due": 1,
  "count_failed_peppol_deliveries": 2,
  "count_collection_decisions_and_batch": categories.CollectionWork(0, 0),
  "count_reminder_batch_ready": 0,
  "count_collection_attention": 0,
  "count_collection_settlements_to_book": 0,
  "count_collected_payments_to_book": 0,
  "count_bank_switch_due": 0,
  "count_payments_verification_due": 0,
  "count_supplier_payee_changes_due": 0,
  "count_documents_to_sign": 0,
  "count_payments_failed_due": 0,
  "count_attested_to_pay_due": 0,
  "count_payments_to_sign_due": 0,
}
TOTAL = 31


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Calls]:
  fakes = {name: Calls(answer) for name, answer in ANSWERS.items()}
  for name, fake in fakes.items():
    monkeypatch.setattr(categories, name, fake)
  fakes["list_open_suggestions"] = Calls([])
  monkeypatch.setattr(aggregate, "list_open_suggestions", fakes["list_open_suggestions"])
  for rollout in ("ARKIV_COMPANY_IDS", "ARKIV_BRAIN_COMPANY_IDS", "INKORG_V2_COMPANY_IDS", "BOOKING_SCREEN_COMPANY_IDS"):
    monkeypatch.setattr(settings, rollout, "")
  return fakes


async def counted(**options: Any) -> dict[str, Any]:
  return await get_worklist_counts(SESSION, COMPANY, **options)


@pytest.mark.asyncio
class TestCounts:
  async def test_every_category_and_the_total(self, reads: dict[str, Calls]) -> None:
    answer = await counted()
    assert set(answer["counts"]) == set(WORKLIST_CATEGORIES)
    expected = {
      "book_transaction": 4,
      "book_skattekonto": 7,
      "inbox_document": 6,
      "suggested_match": 2,
      "supplier_invoice_approval": 1,
      "verifikat_missing_document": 3,
      "overdue_invoice": 5,
      "deadline_action": 1,
      "pending_operations": 2,
      "reconciliation_due": 1,
      "expense_payout": 2,
      "skattekonto_payment_due": 1,
      "peppol_delivery_failed": 2,
    }
    zero = (
      "suggestion",
      "document_relevance",
      "document_unclassified",
      "document_field_review",
      "agreement_payment_missed",
      "arkiv_finding",
      "collection_decision",
      "collection_attention",
      "collection_settlements_to_book",
      "collected_payments_to_book",
      "collection_batch_ready",
      "reminder_batch_ready",
      "bank_switch",
      "payments_verification_renewal",
      "supplier_payee_change",
      "documents_to_sign",
      "payment_failed",
      "attested_to_pay",
      "payments_to_sign",
    )
    # Without the 2 suggested matches, which book_transaction counts, and with the overdue invoices as one.
    assert answer == {
      "counts": {**expected, **dict.fromkeys(zero, 0)},
      "total": TOTAL,
      "overdueInvoices": OVERDUE,
      "inboxHref": "/e/general/invoice-inbox",
    }
    assert all(args == (SESSION, COMPANY) for fake in reads.values() for args, _kwargs in fake.seen)

  @pytest.mark.parametrize(
    ("read", "answer", "changes", "total"),
    [
      ("count_payments_failed_due", 2, {"payment_failed": 2}, 33),
      ("count_bank_switch_due", 2, {"bank_switch": 2}, 33),
      ("count_supplier_payee_changes_due", 2, {"supplier_payee_change": 2}, 33),
      ("count_payments_verification_due", 1, {"payments_verification_renewal": 1}, 32),
      ("list_open_suggestions", [{"suggestion_id": "s1"}, {"suggestion_id": "s2"}], {"suggestion": 2}, 33),
      ("count_collection_settlements_to_book", 2, {"collection_settlements_to_book": 2}, 33),
      ("count_collected_payments_to_book", 3, {"collected_payments_to_book": 3}, 34),
      ("count_collection_attention", 1, {"collection_attention": 1}, 32),
      ("count_collection_decisions_and_batch", categories.CollectionWork(1, 4), {"collection_decision": 1, "collection_batch_ready": 4}, 36),
      ("count_reminder_batch_ready", 3, {"reminder_batch_ready": 3}, 34),
      # One payment run, one visit to Betalningar: however many, one thing to do.
      ("count_attested_to_pay_due", 3, {"attested_to_pay": 3}, 32),
      ("count_payments_to_sign_due", 3, {"payments_to_sign": 3}, 32),
      ("get_overdue_invoices_due", {**OVERDUE, "count": 896}, {"overdue_invoice": 896}, 31),
      ("get_overdue_invoices_due", None, {"overdue_invoice": 0}, 30),
    ],
  )
  async def test_each_read_reaches_its_row_and_the_total(self, reads: dict[str, Calls], read: str, answer: Any, changes: dict[str, int], total: int) -> None:
    before = (await counted())["counts"]
    reads[read].result = answer
    reads[read].seen.clear()
    after = await counted()
    assert after["counts"] == {**before, **changes}
    assert after["total"] == total
    assert reads[read].seen == [((SESSION, COMPANY), {})]

  @pytest.mark.parametrize(("group", "shown"), [({**OVERDUE, "count": 896}, {**OVERDUE, "count": 896}), ({**OVERDUE, "count": 0}, None), (None, None)])
  async def test_the_overdue_rows_facts_travel_with_the_counts(
    self, reads: dict[str, Calls], group: dict[str, Any] | None, shown: dict[str, Any] | None
  ) -> None:
    reads["get_overdue_invoices_due"].result = group
    assert (await counted())["overdueInvoices"] == shown

  async def test_the_signatures_are_this_persons(self, reads: dict[str, Calls]) -> None:
    fake = reads["count_documents_to_sign"]
    fake.result = 4
    user_id = uuid4()
    assert (await counted())["counts"]["documents_to_sign"] == 0
    assert fake.seen == []
    assert (await counted(user_id=user_id))["counts"]["documents_to_sign"] == 4
    assert fake.seen == [((SESSION, COMPANY, user_id), {})]


@pytest.mark.asyncio
class TestReadsTheCallerMade:
  @pytest.mark.parametrize(
    ("option", "value", "read", "category", "count"),
    [
      ("suggested_matches", [{}, {}, {}], "count_suggested_matches", "suggested_match", 3),
      # An empty list was read: nothing waits.
      ("suggested_matches", [], "count_suggested_matches", "suggested_match", 0),
      ("expense_payouts_due", [{}, {}, {}], "count_expense_payouts_due", "expense_payout", 3),
      ("skattekonto_payment_due", {"amount": 1000}, "count_skattekonto_payment_due", "skattekonto_payment_due", 1),
      # None is a value ("nothing to pay in"), not an absent option.
      ("skattekonto_payment_due", None, "count_skattekonto_payment_due", "skattekonto_payment_due", 0),
      ("payments_verification_due", {"days_left": 3}, "count_payments_verification_due", "payments_verification_renewal", 1),
      ("payments_verification_due", None, "count_payments_verification_due", "payments_verification_renewal", 0),
      ("missing_underlag", {"total": 8, "sampled": 8, "top": None}, "count_verifikat_missing_document", "verifikat_missing_document", 8),
      ("bank_switch_due", [{}], "count_bank_switch_due", "bank_switch", 1),
      ("supplier_payee_changes_due", [{}], "count_supplier_payee_changes_due", "supplier_payee_change", 1),
      ("payments_failed_due", [{}], "count_payments_failed_due", "payment_failed", 1),
      ("open_suggestions", [{}], "list_open_suggestions", "suggestion", 1),
      ("documents_to_sign", [{}, {}], "count_documents_to_sign", "documents_to_sign", 2),
      ("attested_to_pay_due", {"count": 2}, "count_attested_to_pay_due", "attested_to_pay", 2),
      ("attested_to_pay_due", None, "count_attested_to_pay_due", "attested_to_pay", 0),
      ("payments_to_sign_due", {"count": 2}, "count_payments_to_sign_due", "payments_to_sign", 2),
      ("payments_to_sign_due", None, "count_payments_to_sign_due", "payments_to_sign", 0),
    ],
  )
  async def test_are_counted_instead_of_read_again(self, reads: dict[str, Calls], option: str, value: Any, read: str, category: str, count: int) -> None:
    reads[read].result = [{}] * 99 if read == "list_open_suggestions" else 99
    answer = await counted(**{"user_id": uuid4(), option: value})
    assert answer["counts"][category] == count
    assert reads[read].seen == []


@pytest.mark.asyncio
class TestRollouts:
  async def test_the_documents_rows_follow_the_section_and_the_brain(self, reads: dict[str, Calls], monkeypatch: pytest.MonkeyPatch) -> None:
    section = {"document_relevance": "count_held_documents", "document_unclassified": "count_unclassified_documents"}
    brain = {
      "document_field_review": "count_document_field_reviews",
      "agreement_payment_missed": "count_missed_agreement_payments",
      "arkiv_finding": "count_arkiv_findings",
    }
    for count, read in enumerate([*section.values(), *brain.values()], start=2):
      reads[read].result = count

    async def shown() -> tuple[list[int], int]:
      answer = await counted()
      return [answer["counts"][category] for category in (*section, *brain)], answer["total"]

    # Neither: nothing is read, the pages the rows lead to are 404 here.
    assert await shown() == ([0, 0, 0, 0, 0], TOTAL)
    assert all(reads[read].seen == [] for read in (*section.values(), *brain.values()))
    monkeypatch.setattr(settings, "ARKIV_COMPANY_IDS", COMPANY)
    assert await shown() == ([2, 3, 0, 0, 0], TOTAL + 5)
    assert all(reads[read].seen == [] for read in brain.values())
    monkeypatch.setattr(settings, "ARKIV_BRAIN_COMPANY_IDS", COMPANY)
    assert await shown() == ([2, 3, 4, 5, 6], TOTAL + 20)

  async def test_the_booking_screens_figures_only_where_it_is_switched_on(self, reads: dict[str, Calls], monkeypatch: pytest.MonkeyPatch) -> None:
    assert "toBook" not in await counted()
    assert reads["count_open_bank_rows"].seen == reads["count_found_pairs"].seen == []
    monkeypatch.setattr(settings, "BOOKING_SCREEN_COMPANY_IDS", "*")
    answer = await counted()
    assert answer["toBook"] == {"bankRows": 9, "foundPairs": 1}
    # The triage count and the total are what they were.
    assert (answer["counts"]["book_transaction"], answer["total"]) == (4, TOTAL)

  async def test_says_where_the_inbox_lives(self, reads: dict[str, Calls], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "INKORG_V2_COMPANY_IDS", COMPANY)
    assert (await counted())["inboxHref"] == "/inkorg"


def fails(category: str, error: Exception) -> Callable[..., int]:
  def read(_session: Any, company_id: Any) -> int:
    return categories.log_and_zero(category, company_id, error)

  return read


class PgError(Exception):
  def __init__(self, sqlstate: str) -> None:
    super().__init__("boom")
    self.sqlstate = sqlstate


@pytest.mark.asyncio
class TestFailedReads:
  async def test_say_the_counts_are_incomplete(self, reads: dict[str, Calls]) -> None:
    reads["count_unbooked_transactions"].result = fails("book_transaction", PgError("57014"))
    answer = await counted()
    assert (answer["counts"]["book_transaction"], answer["incomplete"]) == (0, True)
    # A complete read keeps the payload's shape: no flag at all, and nothing left over from the one before.
    reads["count_unbooked_transactions"].result = 4
    assert "incomplete" not in await counted()

  async def test_are_noticed_only_while_someone_watches(self) -> None:
    with categories.watch_count_failures() as failed:
      assert categories.log_and_zero("inbox_document", COMPANY, PgError("57014")) == 0
    categories.log_and_zero("book_transaction", COMPANY, PgError("57014"))
    assert failed == ["inbox_document"]

  async def test_a_schema_gap_is_not_a_failed_read(self, reads: dict[str, Calls]) -> None:
    reads["count_unbooked_transactions"].result = fails("book_transaction", PgError("42703"))
    assert "incomplete" not in await counted()


@pytest.mark.asyncio
class TestInboxCompanions:
  async def test_names_the_receipts_riding_on_their_invoice_and_the_open_halves_of_a_booked_purchase(self, monkeypatch: pytest.MonkeyPatch) -> None:
    read = Calls({"invoice": {"role": "invoice"}, "receipt": {"role": "receipt"}, "half": {"role": "booked_companion"}})
    monkeypatch.setattr(inbox_companions, "read_inbox_pairings", read)
    rows = [{"id": "invoice"}, {"id": "receipt"}, {"id": "half"}]
    assert await inbox_companions.inbox_companion_ids(SESSION, COMPANY)(rows) == {"receipt", "half"}
    assert read.seen == [((SESSION, COMPANY, rows), {"read_deliveries": True})]

  async def test_the_inbox_count_gets_them(self, reads: dict[str, Calls], session: AsyncSession, tenant: Seeded) -> None:
    await get_worklist_counts(session, tenant.company_id)
    [(_args, kwargs)] = reads["count_inbox_documents"].seen
    assert await kwargs["companion_ids"]([]) == frozenset()


class TestAiTasks:
  def test_lists_what_waits_in_render_order(self) -> None:
    assert list_ai_tasks({}) == list_ai_tasks(dict.fromkeys(AI_TASK_ORDER, 0)) == []
    assert list_ai_tasks({"overdue_invoice": 3, "verifikat_missing_document": 2, "inbox_document": 5, "book_transaction": 7}) == [
      {"category": "book_transaction", "count": 7},
      {"category": "inbox_document", "count": 5},
      {"category": "verifikat_missing_document", "count": 2},
      {"category": "overdue_invoice", "count": 3},
    ]

  def test_skips_what_no_agent_can_clear(self) -> None:
    counts = {"pending_operations": 4, "expense_payout": 2, "skattekonto_payment_due": 1, "overdue_invoice": 1}
    assert list_ai_tasks(counts) == [{"category": "overdue_invoice", "count": 1}]

  @pytest.mark.asyncio
  async def test_every_task_is_a_worklist_category(self, reads: dict[str, Calls]) -> None:
    assert set(AI_TASK_ORDER) <= set((await counted())["counts"])
