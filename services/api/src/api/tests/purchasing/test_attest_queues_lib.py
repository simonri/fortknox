"""Port of src/lib/supplier-invoices/__tests__/attest-queues.test.ts (18). The rules run on dicts, the loaders on the
real tables."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.models.user import User
from api.supplier_invoices import attest_queues
from api.supplier_invoices.attest_policy import NO_ATTEST_POLICY
from api.supplier_invoices.attest_queues import attest_queue_of, load_attest_queues, load_to_pay_queue, payment_order_read_chunks
from api.tests.banking.categorize_fakes import set_settings
from api.tests.purchasing.attest_fakes import fail_reads
from api.tests.purchasing.si_fakes import add_attest_policy, insert_payment_order, insert_si, insert_supplier, put
from api.tests.tenancy.conftest import make_company
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

POLICY: dict[str, Any] = {**NO_ATTEST_POLICY, "enabled": True, "attesters": ["kim"]}
ATTESTED_AT = "2026-10-31T10:00:00Z"
ATTESTED = {"status": "approved", "approved_at": ATTESTED_AT}
EMPTY = {"count": 0, "next_due": None, "overdue": 0}


def invoice(**overrides: Any) -> dict[str, Any]:
  return {
    "id": "inv-1",
    "company_id": "c1",
    "user_id": "alex",
    "status": "registered",
    "approved_at": None,
    "due_date": "2026-11-19",
    "remaining_amount": Decimal(11250),
    "auto_debit": False,
    "is_credit_note": False,
    "currency": "SEK",
    "total": Decimal(11250),
    "total_sek": None,
    "exchange_rate": None,
    **overrides,
  }


def queue_of(facts: dict[str, Any], *, policy: Any = POLICY, method: str = "accrual", left_out: bool = False) -> str | None:
  return attest_queue_of(policy, method, facts, left_out)


class TestAttestQueueOf:
  async def test_waits_for_attest_until_attested_then_is_ready_to_pay(self) -> None:
    assert queue_of(invoice()) == "waiting"
    assert queue_of(invoice(**ATTESTED)) == "ready"
    # An attested invoice that has fallen due stays the payer's to pay.
    assert queue_of(invoice(status="overdue", approved_at=ATTESTED_AT, due_date="2026-09-15")) == "ready"

  async def test_has_no_queues_where_no_policy_governs_and_none_for_a_credit_note(self) -> None:
    assert queue_of(invoice(), policy=NO_ATTEST_POLICY) is None
    assert queue_of(invoice(), method="cash") is None
    assert queue_of(invoice(is_credit_note=True)) is None

  async def test_counts_an_invoice_under_the_threshold_as_ready_attested_or_not(self) -> None:
    policy = {**POLICY, "threshold_amount": Decimal(20000)}
    assert queue_of(invoice(), policy=policy) == "ready"
    assert queue_of(invoice(**ATTESTED), policy=policy) == "ready"

  async def test_is_no_longer_the_payers_once_settled_at_the_bank_or_debited_by_the_supplier(self) -> None:
    assert queue_of(invoice(status="paid", approved_at=ATTESTED_AT, remaining_amount=Decimal(0))) is None
    assert queue_of(invoice(**ATTESTED, remaining_amount=Decimal("0.004"))) is None
    assert queue_of(invoice(**ATTESTED), left_out=True) is None
    assert queue_of(invoice(**ATTESTED, auto_debit=True)) is None

  async def test_keeps_a_part_paid_attested_invoice_ready(self) -> None:
    # 10 000 kr attested, 4 000 kr matched: 6 000 kr still to pay.
    part_paid = invoice(status="partially_paid", approved_at=ATTESTED_AT, total=Decimal(10000), remaining_amount=Decimal(6000))
    assert queue_of(part_paid) == "ready"
    # Unattested and part paid cannot be attested any more: it waits on nobody.
    assert queue_of({**part_paid, "approved_at": None}) is None


class TestPaymentOrderReadChunks:
  async def test_fills_each_read_to_the_cap_one_companys_invoices_spanning_reads_when_they_must(self) -> None:
    reads = payment_order_read_chunks({c: [f"{c}{i}" for i in range(100)] for c in ("a", "b", "c")})
    assert [len(r["company_ids"]) + len(r["invoice_ids"]) for r in reads] == [150, 53 + 97, 5]
    assert [r["company_ids"] for r in reads] == [["a", "b"], ["b", "c"], ["c"]]
    assert len({i for r in reads for i in r["invoice_ids"]}) == 300
    assert payment_order_read_chunks({}) == []


class Books:
  """Companies of one user, their attest policy, method and invoices as rows; `reads` holds every read's parameters by
  the table it reads."""

  def __init__(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.user = session, user
    self.reads: list[tuple[str, dict[str, Any]]] = []
    self._suppliers: dict[str, str] = {}
    real = attest_queues.read_rows

    async def recorded(session: AsyncSession, sql: str, params: Any) -> list[dict[str, Any]]:
      self.reads.append((sql.split(" FROM ")[1].split()[0], dict(params)))
      return await real(session, sql, params)

    monkeypatch.setattr(attest_queues, "read_rows", recorded)

  def reads_of(self, table: str) -> list[dict[str, Any]]:
    return [params for name, params in self.reads if name == table]

  async def company(self, method: str = "accrual", *, policy: bool = True, **columns: Any) -> str:
    company = await make_company(self.session, self.user, active=False)
    await set_settings(self.session, company, accounting_method=method)
    if policy:
      await add_attest_policy(self.session, company, [self.user], **columns)
    self._suppliers[str(company)] = await insert_supplier(self.session, company, self.user.id, supplier_id=str(uuid4()))
    return str(company)

  async def invoice(self, company: str, **columns: Any) -> str:
    values = {"due_date": "2026-11-19", "total": 11250, "supplier_invoice_number": f"LF-{uuid4().hex[:8]}", **columns}
    values.setdefault("remaining_amount", values["total"])
    return await insert_si(self.session, UUID(company), self.user.id, supplier_id=self._suppliers[company], **values)

  async def order(self, company: str, invoice_id: str, status: str, **columns: Any) -> None:
    await insert_payment_order(self.session, UUID(company), self.user, invoice_id, status=status, provider="open_payments", **columns)

  async def payment(self, company: str, invoice_id: str, amount: int) -> UUID:
    values = {"user_id": self.user.id, "company_id": UUID(company), "supplier_invoice_id": invoice_id, "payment_date": date(2026, 10, 30)}
    return (await put(self.session, "supplier_invoice_payments", {**values, "amount": amount, "currency": "SEK"}))["id"]


@pytest.fixture
def books(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  return Books(session, user, monkeypatch)


async def queues_of(books: Books, companies: Sequence[str], today: str, **options: Any) -> dict[str, Any]:
  return dict(await load_attest_queues(books.session, companies, today, **options))


class TestLoadAttestQueues:
  async def seed(self, books: Books) -> tuple[str, str]:
    """An attesting company, and its invoice whose newest payment the bank refused."""
    c1 = await books.company()
    # Two invoices due 15 Sep, not attested: waiting, both fallen due on 31 Oct.
    await books.invoice(c1, due_date="2026-09-15", status="overdue", total=29625)
    await books.invoice(c1, due_date="2026-09-15", status="overdue", total=24375)
    # Due 19 Nov, attested: ready to pay.
    await books.invoice(c1, **ATTESTED)
    # Attested and already at the bank: nobody's to pay.
    await books.order(c1, await books.invoice(c1, **ATTESTED, due_date="2026-11-02"), "awaiting_signature")
    # Attested, 4 000 of 10 000 kr paid by an executed order matched to it: the rest is still to pay.
    part_paid = await books.invoice(
      c1, status="partially_paid", approved_at=ATTESTED_AT, due_date="2026-11-25", total=10000, paid_amount=4000, remaining_amount=6000
    )
    await books.order(c1, part_paid, "executed", supplier_invoice_payment_id=await books.payment(c1, part_paid, 4000))
    # Attested, one attempt rejected and a newer one failed: still to pay, its own Att göra row.
    refused = await books.invoice(c1, **ATTESTED, due_date="2026-11-20")
    await books.order(c1, refused, "rejected")
    await books.order(c1, refused, "failed")
    return c1, refused

  async def test_counts_each_attesting_companys_queues_with_the_nearest_due_date_and_the_fallen_due_ones(self, books: Books) -> None:
    c1, _ = await self.seed(books)
    policy_off = await books.company(enabled=False)
    kontant = await books.company("cash")
    for company in (policy_off, kontant):
      await books.invoice(company)
    queues = await queues_of(books, [c1, policy_off, kontant], "2026-10-31")
    # Policy off, and kontantmetoden: no attest step, no queues.
    assert queues == {
      c1: {
        "waiting": {"count": 2, "next_due": "2026-09-15", "overdue": 2},
        # The attested one due 19 Nov, the refused one 20 Nov, the part-paid one 25 Nov.
        "ready": {"count": 3, "next_due": "2026-11-19", "overdue": 0},
      }
    }
    assert len(books.reads_of("payment_orders")) == 1

  async def test_leaves_out_what_another_row_shows_asking_only_when_an_invoice_could_be_ready(self, books: Books) -> None:
    c1, refused = await self.seed(books)
    asked: list[str] = []

    async def shown() -> set[str]:
      asked.append("shown")
      return {refused}

    queues = await queues_of(books, [c1], "2026-10-31", leave_out=shown)
    assert queues[c1]["ready"] == {"count": 2, "next_due": "2026-11-19", "overdue": 0}
    assert asked == ["shown"]

    # Nothing attested: nothing could be ready, so the other row is not asked.
    waiting_only = await books.company()
    await books.invoice(waiting_only, due_date="2026-09-15", status="overdue")
    queues = await queues_of(books, [waiting_only], "2026-10-31", leave_out=shown)
    assert queues[waiting_only]["waiting"]["count"] == 1
    assert asked == ["shown"]

  async def test_reads_the_payment_orders_of_a_few_companies_in_one_read(self, books: Books) -> None:
    companies = [await books.company(), await books.company()]
    for company in companies:
      await books.invoice(company, **ATTESTED)
    queues = await queues_of(books, companies, "2026-10-31")
    assert [queues[c]["ready"]["count"] for c in companies] == [1, 1]
    assert len(books.reads_of("payment_orders")) == 1

  async def test_keeps_every_orders_read_at_150_ids_company_and_invoice_ids_together(self, books: Books) -> None:
    companies = [await books.company() for _ in range(60)]
    # Three attested invoices per client: 180 invoice ids and 60 company ids.
    ids = {await books.invoice(company, **ATTESTED) for company in companies for _ in range(3)}
    queues = await queues_of(books, companies, "2026-10-31")
    assert [queues[c]["ready"]["count"] for c in companies] == [3] * 60
    reads = books.reads_of("payment_orders")
    assert len(reads) > 1
    assert all(len(r["companies"]) + len(r["invoices"]) <= 150 for r in reads)
    assert {i for r in reads for i in r["invoices"]} == ids

  async def test_reads_nothing_past_the_policies_when_no_company_attests(self, books: Books) -> None:
    company = await books.company(policy=False)
    assert await queues_of(books, [company], "2026-10-31") == {}
    assert [table for table, _ in books.reads] == ["company_attest_policies"]

  async def test_raises_when_it_cannot_tell_so_each_surface_chooses_how_to_degrade(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await books.company()
    fail_reads(monkeypatch, attest_queues, "company_attest_policies")
    with pytest.raises(DBAPIError):
      await load_attest_queues(books.session, [company], "2026-10-31")


class TestATickedInlagdIBankenInTheToPayCounts:
  READY = {"count": 3, "next_due": "2026-11-05", "overdue": 1}

  async def seed(self, books: Books, company: str) -> str:
    """Four attested invoices on 12 Nov: plain, ticked and not due, ticked and fallen due, ticked then un-ticked."""
    tick = "2026-11-10T09:00:00Z"
    await books.invoice(company, **ATTESTED, due_date="2026-11-25")
    await books.invoice(company, **ATTESTED, due_date="2026-11-30", bank_entered_at=tick)
    await books.invoice(company, status="overdue", approved_at=ATTESTED_AT, due_date="2026-11-05", bank_entered_at=tick)
    await books.invoice(company, **ATTESTED, due_date="2026-11-28", bank_entered_at=None)
    return company

  async def test_leaves_the_ticked_one_out_of_ready_until_it_falls_due_where_the_policy_governs(self, books: Books) -> None:
    company = await self.seed(books, await books.company())
    assert (await queues_of(books, [company], "2026-11-12"))[company]["ready"] == self.READY

  async def test_counts_the_same_way_in_att_gora_where_the_policy_governs(self, books: Books) -> None:
    company = await self.seed(books, await books.company())
    assert await load_to_pay_queue(books.session, company, "2026-11-12") == {"queue": self.READY}

  async def test_counts_the_same_way_for_a_company_without_an_attest_queue(self, books: Books) -> None:
    company = await self.seed(books, await books.company("cash", policy=False))
    assert await load_to_pay_queue(books.session, company, "2026-11-12") == {"queue": self.READY}


class TestTheByrasRedoAttBetalaAndTheAttGoraBetalaRowAreOnePopulation:
  async def test_counts_the_unattested_invoice_under_the_threshold_in_both_and_neither_the_held_one_nor_the_one_at_the_bank(self, books: Books) -> None:
    company = await books.company(threshold_amount=10_000)
    await books.invoice(company, total=50_000, due_date="2026-11-20")
    below = await books.invoice(company, total=2_000, due_date="2026-11-25")
    at_bank = await books.invoice(company, total=3_000, due_date="2026-11-18")
    await books.order(company, at_bank, "awaiting_signature")

    byra = (await queues_of(books, [company], "2026-11-12"))[company]
    # The bank is asked about every invoice the policy does not hold, attested or not.
    assert set(books.reads_of("payment_orders")[0]["invoices"]) == {below, at_bank}
    att_gora = await load_to_pay_queue(books.session, company, "2026-11-12")

    assert byra["ready"] == {"count": 1, "next_due": "2026-11-25", "overdue": 0}
    assert att_gora["queue"] == byra["ready"]
    assert byra["waiting"] == {"count": 1, "next_due": "2026-11-20", "overdue": 0}


class TestLoadToPayQueue:
  async def test_counts_an_unattested_invoice_of_a_company_without_a_policy(self, books: Books) -> None:
    company = await books.company(policy=False)
    assert await load_to_pay_queue(books.session, company, "2026-11-12") == {"queue": EMPTY}
    await books.invoice(company, due_date="2026-11-25")
    assert (await load_to_pay_queue(books.session, company, "2026-11-12"))["queue"]["count"] == 1

  async def test_leaves_out_what_the_policy_holds_back_and_counts_what_it_lets_through_below_its_threshold(self, books: Books) -> None:
    company = await books.company(threshold_amount=10_000)
    await books.invoice(company, total=50_000, due_date="2026-11-20")
    small = await books.invoice(company, total=2_000, due_date="2026-11-25")
    await books.invoice(company, **ATTESTED, total=50_000, due_date="2026-11-30")
    assert (await load_to_pay_queue(books.session, company, "2026-11-12"))["queue"] == {"count": 2, "next_due": "2026-11-25", "overdue": 0}

    async def shown() -> set[str]:
      return {small}

    left = await load_to_pay_queue(books.session, company, "2026-11-12", leave_out=shown)
    assert left["queue"] == {"count": 1, "next_due": "2026-11-30", "overdue": 0}
