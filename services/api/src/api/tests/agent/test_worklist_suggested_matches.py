"""The bank rows one click books, over real rows. Ports of src/lib/worklist/__tests__/{invoice-combinations,
invoice-combinations-many-sets}.test.ts and the suggestions of categories.test.ts."""

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from api.agent.worklist import suggested_matches
from api.agent.worklist.suggested_matches import (
  list_expense_payout_suggestions,
  list_invoice_combination_suggestions,
  list_rot_rut_payout_set_suggestions,
  list_suggested_matches,
)
from api.invoices.matchable_statuses import MATCHABLE_INVOICE_STATUSES, MATCHABLE_SUPPLIER_INVOICE_STATUSES
from api.tests.agent.worklist_world import OTHER, LogLines, Work
from api.tests.banking.ingest_world import statements
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def payout_request(work: Work, name: str, requested: Any, **columns: Any) -> str:
  row = {"deduction_type": "rot", "status": "submitted", "file_name": "b.xml"}
  return await work.insert("rot_rut_payout_requests", name=name, requested_total=Decimal(str(requested)), **{**row, **columns})


def rows_of(matches: list[dict[str, Any]]) -> list[str]:
  return [match["transaction_id"] for match in matches]


class TestHints:
  async def matches(self, work: Work, limit: int = 20) -> list[dict[str, Any]]:
    return await list_suggested_matches(work.session, work.company_id, limit)

  async def test_each_hint_is_a_row_to_confirm_newest_first(self, work: Work) -> None:
    invoice = await work.owed(await work.customer("Kund AB"), "F-2026-12", 423)
    bill = await work.supplier_invoice(await work.supplier("Telia AB"), total=549, supplier_invoice_number="TEL-99")
    request = await payout_request(work, "ROT 2026-07", 3500, decided_total=3000)
    bank = {
      "supplier_invoice": await work.bank_row(-549, "2026-05-30", description="TELIA", potential_supplier_invoice_id=bill),
      "invoice": await work.bank_row(423, "2026-06-01", description="ICA BANKEN", potential_invoice_id=invoice),
      "rot_rut_payout": await work.bank_row(3000, "2026-07-10", description="Skatteverket", potential_rot_rut_payout_request_id=request),
    }
    base = {"transaction_currency": "SEK"}
    assert await self.matches(work) == [
      {
        **base,
        "transaction_id": bank["rot_rut_payout"],
        "transaction_date": "2026-07-10",
        "transaction_description": "Skatteverket",
        "transaction_amount": 3000,
        "kind": "rot_rut_payout",
        "candidate_id": request,
        "candidate_number": "ROT 2026-07",
        "counterparty_name": "Skatteverket",
        "candidate_total": 3000,
      },
      {
        **base,
        "transaction_id": bank["invoice"],
        "transaction_date": "2026-06-01",
        "transaction_description": "ICA BANKEN",
        "transaction_amount": 423,
        "kind": "invoice",
        "candidate_id": invoice,
        "candidate_number": "F-2026-12",
        "counterparty_name": "Kund AB",
        "candidate_total": 423,
      },
      {
        **base,
        "transaction_id": bank["supplier_invoice"],
        "transaction_date": "2026-05-30",
        "transaction_description": "TELIA",
        "transaction_amount": -549,
        "kind": "supplier_invoice",
        "candidate_id": bill,
        "candidate_number": "TEL-99",
        "counterparty_name": "Telia AB",
        "candidate_total": 549,
      },
    ]
    assert rows_of(await self.matches(work, 1)) == [bank["rot_rut_payout"]]

  async def test_a_hint_stands_only_while_its_invoice_can_take_the_payment(self, work: Work) -> None:
    """The hint columns are written once: an invoice another bank row settled leaves its pointer behind."""
    customer, supplier = await work.customer(), await work.supplier()
    offered = []
    for number, status in enumerate((*MATCHABLE_INVOICE_STATUSES, "draft", "paid", "credited")):
      row = await work.bank_row(100 + number, potential_invoice_id=await work.owed(customer, str(number), 100, status=status))
      offered += [row] if status in MATCHABLE_INVOICE_STATUSES else []
    for number, status in enumerate((*MATCHABLE_SUPPLIER_INVOICE_STATUSES, "paid", "credited")):
      row = await work.bank_row(-1000 - number, potential_supplier_invoice_id=await work.supplier_invoice(supplier, total=7, status=status))
      offered += [row] if status in MATCHABLE_SUPPLIER_INVOICE_STATUSES else []
    await work.bank_row(1, potential_invoice_id=await work.owed(customer, "x", 100, remaining_amount=0))
    await work.bank_row(-1, potential_supplier_invoice_id=await work.supplier_invoice(supplier, remaining_amount=0))
    await work.bank_row(2, potential_invoice_id=await work.owed(customer, "y", 100, company_id=OTHER))
    await work.bank_row(3, potential_invoice_id=str(uuid4()))
    await work.bank_row(4, potential_rot_rut_payout_request_id=await payout_request(work, "bokförd", 4, settlement_journal_entry_id=str(uuid4())))
    await work.bank_row(5, potential_rot_rut_payout_request_id=await payout_request(work, "avslag", 5, status="rejected"))
    assert set(rows_of(await self.matches(work))) == set(offered)

  async def test_a_reviewed_or_ignored_row_has_no_suggestion_and_an_invoice_wins_over_a_bill(self, work: Work) -> None:
    hint = {"potential_invoice_id": await work.owed(await work.customer(), "1", 100)}
    await work.bank_row(100, is_business=True, **hint)
    await work.bank_row(100, is_ignored=True, **hint)
    await work.bank_row(100, company_id=OTHER, **hint)
    both = await work.bank_row(100, potential_supplier_invoice_id=await work.supplier_invoice(), **hint)
    assert [(match["transaction_id"], match["kind"]) for match in await self.matches(work)] == [(both, "invoice")]

  async def test_a_failed_read_lists_nothing_and_names_the_company(self, work: Work, worklist_log: LogLines) -> None:
    await work.bank_row(100, potential_invoice_id=await work.owed(await work.customer(), "1", 100))
    async with work.unreadable("potential_supplier_invoice_id"):
      assert await self.matches(work) == []
    [(message, fields)] = worklist_log.errors
    assert message == "worklist listSuggestedMatches failed"
    assert fields == {"companyId": str(work.company_id), "reason": "boom", "code": "P0001"}

  async def test_every_kind_is_in_the_one_list_and_a_row_has_one_suggestion(self, work: Work) -> None:
    supplier = await work.supplier()
    bill, *_set = [await work.supplier_invoice(supplier, total=total) for total in (100, 2000, 9028)]
    hinted = await work.bank_row(-100, "2026-10-20", potential_supplier_invoice_id=bill)
    # Equals the hinted bill and the 2 000 one: the bill is about to be settled, so no set may hold it.
    await work.bank_row(-2100)
    several = await work.bank_row(-11028)
    await work.claim("Anna Berg", 1596, "2026-09-02", str(uuid4()))
    payout = await work.bank_row(-1596)
    for name, total in (("ROT 1", 3000), ("ROT 2", 2250)):
      await payout_request(work, name, total)
    bundle = await work.bank_row(5250)
    assert [(match["transaction_id"], match["kind"]) for match in await self.matches(work)] == [
      (hinted, "supplier_invoice"),
      (payout, "expense_payout"),
      (bundle, "rot_rut_payout"),
      (several, "supplier_invoice"),
    ]

  async def test_a_hinted_row_is_not_offered_a_set_too(self, work: Work) -> None:
    supplier = await work.supplier()
    hinted, *_set = [await work.supplier_invoice(supplier, total=total) for total in (100, 2000, 9028)]
    row = await work.bank_row(-11028)
    assert [match["transaction_id"] for match in await self.matches(work)] == [row]
    await work.session.execute(text("UPDATE transactions SET potential_supplier_invoice_id = :s WHERE id = :t"), {"s": hinted, "t": row})
    [match] = await self.matches(work)
    assert match["candidate_id"] == hinted


class TestExpensePayouts:
  async def test_an_outflow_that_equals_one_persons_open_total(self, work: Work) -> None:
    anna = str(uuid4())
    claims = [await work.claim("Anna Berg", 1196, "2026-09-02", anna), await work.claim("Anna Berg", 400, "2026-09-06", anna)]
    await work.claim("Jakob", 1240, "2026-09-03")
    row = await work.bank_row(-1596, "2026-09-10", description="Överföring Anna Berg")
    await work.bank_row(-2450, "2026-09-10")
    await work.bank_row(-1240, "2026-09-10", is_business=True)
    await work.bank_row(-1240, "2026-09-10", is_ignored=True)
    await work.bank_row(1596, "2026-09-10")
    [match] = await list_expense_payout_suggestions(work.session, work.company_id)
    assert {**match, "claim_ids": set(match["claim_ids"])} == {
      "transaction_id": row,
      "transaction_date": "2026-09-10",
      "transaction_description": "Överföring Anna Berg",
      "transaction_amount": -1596,
      "transaction_currency": "SEK",
      "kind": "expense_payout",
      "candidate_id": anna,
      "candidate_number": None,
      "counterparty_name": "Anna Berg",
      "candidate_total": 1596,
      "claim_ids": set(claims),
    }

  async def test_reads_no_bank_rows_without_an_open_claim(self, work: Work) -> None:
    async with statements(work.session) as seen:
      assert await list_expense_payout_suggestions(work.session, work.company_id) == []
    assert not [sql for sql in seen if "FROM transactions" in sql]


class TestRotRutSets:
  async def test_a_transfer_that_is_the_sum_of_several_begaran(self, work: Work) -> None:
    requests = [await payout_request(work, "ROT 2026-07", "3000.00"), await payout_request(work, "RUT 2026-07", "2250.00", deduction_type="rut")]
    bundle = await work.bank_row(5250, "2026-07-12", description="SKATTEVERKET")
    # Newer rows of the same sum: one has an invoice hint, one is booked.
    await work.bank_row(4000, "2026-07-11", description="Kund AB")
    await work.bank_row(5250, "2026-07-13", potential_invoice_id=str(uuid4()))
    await work.bank_row(5250, "2026-07-14", journal_entry_id=str(uuid4()))
    [match] = await list_rot_rut_payout_set_suggestions(work.session, work.company_id)
    assert set(match.pop("request_ids")) == set(requests)
    assert set(match.pop("candidate_number").split(" + ")) == {"ROT 2026-07", "RUT 2026-07"}
    assert match.pop("candidate_id") in requests
    assert match == {
      "transaction_id": bundle,
      "transaction_date": "2026-07-12",
      "transaction_description": "SKATTEVERKET",
      "transaction_amount": 5250,
      "transaction_currency": "SEK",
      "kind": "rot_rut_payout",
      "counterparty_name": "Skatteverket",
      "candidate_total": 5250,
    }

  async def test_nothing_for_fewer_than_two_open_begaran_or_a_begaran_another_row_settles(self, work: Work) -> None:
    hinted = await payout_request(work, "ROT 1", 3000)
    async with statements(work.session) as seen:
      assert await list_rot_rut_payout_set_suggestions(work.session, work.company_id) == []
    assert not [sql for sql in seen if "FROM transactions" in sql]
    await payout_request(work, "ROT 2", 2250)
    await work.bank_row(5250)
    assert len(await list_rot_rut_payout_set_suggestions(work.session, work.company_id)) == 1
    await work.bank_row(3000, potential_rot_rut_payout_request_id=hinted)
    assert await list_rot_rut_payout_set_suggestions(work.session, work.company_id) == []


class TestInvoiceCombinations:
  """One internet-bank payment of two invoices from the same supplier (PH 192)."""

  async def pool(self, work: Work) -> tuple[str, str]:
    supplier = await work.supplier("Leverantören AB")
    big = await work.supplier_invoice(supplier, total=9028, status="approved", supplier_invoice_number="F-big")
    small = await work.supplier_invoice(supplier, total=2000, status="approved", due_date="2026-10-17", supplier_invoice_number=None, arrival_number=7)
    await work.supplier_invoice(await work.supplier("Annan AB"), total=4500)
    return big, small

  async def sets(self, work: Work, limit: int = 20, **taken: Any) -> list[dict[str, Any]]:
    return await list_invoice_combination_suggestions(work.session, work.company_id, limit, **taken)

  async def test_a_payment_of_two_invoices_of_one_supplier_as_batch_allocations(self, work: Work) -> None:
    big, small = await self.pool(work)
    row = await work.bank_row(-11028, description="Bg-bet. via internet")
    await work.bank_row(-150)
    await work.bank_row(-11028, "2026-10-13", is_business=True)
    await work.bank_row(-11028, "2026-10-13", journal_entry_id=str(uuid4()))
    assert await self.sets(work) == [
      {
        "transaction_id": row,
        "transaction_date": "2026-10-12",
        "transaction_description": "Bg-bet. via internet",
        "transaction_amount": -11028,
        "transaction_currency": "SEK",
        "kind": "supplier_invoice",
        "candidate_id": small,
        # The batch dialog's label for an invoice without the supplier's number.
        "candidate_number": "LF-7 + F-big",
        "counterparty_name": "Leverantören AB",
        "candidate_total": 11028,
        # Oldest due date first, each at what it still owes.
        "allocations": [
          {"kind": "supplier_invoice", "supplier_invoice_id": small, "amount": 2000},
          {"kind": "supplier_invoice", "supplier_invoice_id": big, "amount": 9028},
        ],
      }
    ]

  async def test_a_customer_paying_two_invoices_in_one_transfer(self, work: Work) -> None:
    customer = await work.customer("Kund AB")
    first = await work.owed(customer, "1001", "400.50", invoice_date="2026-09-01", due_date="2026-10-01", status="overdue")
    second = await work.owed(customer, "1002", "599.50", invoice_date="2026-09-15", due_date="2026-10-15")
    await work.bank_row(1000)
    [match] = await self.sets(work)
    assert (match["kind"], match["candidate_number"], match["counterparty_name"]) == ("invoice", "1001 + 1002", "Kund AB")
    assert match["allocations"] == [
      {"kind": "customer_invoice", "invoice_id": first, "amount": Decimal("400.5")},
      {"kind": "customer_invoice", "invoice_id": second, "amount": Decimal("599.5")},
    ]

  async def test_reads_no_bank_rows_without_two_open_invoices_of_one_counterparty(self, work: Work) -> None:
    big, _small = await self.pool(work)
    await work.bank_row(-11028)
    async with statements(work.session) as seen:
      # big is about to be settled by another row's hint: no other invoice of the supplier pairs.
      assert await self.sets(work, taken_invoices={big}) == []
    assert not [sql for sql in seen if "FROM transactions" in sql]

  async def test_leaves_out_a_row_another_suggestion_covers_and_a_bankgirot_split(self, work: Work) -> None:
    await self.pool(work)
    row = await work.bank_row(-11028)
    assert len(await self.sets(work)) == 1
    assert await self.sets(work, taken_transactions={row}) == []
    await work.session.execute(text("UPDATE transactions SET potential_match_method = 'bankgiro_split' WHERE id = :t"), {"t": row})
    assert await self.sets(work) == []

  @pytest.mark.parametrize(("status", "offered"), [("approved", 0), ("partially_paid", 1)])
  async def test_an_invoice_that_says_unpaid_but_has_a_payment_voucher_is_not_offered(self, work: Work, status: str, offered: int) -> None:
    supplier = await work.supplier()
    paid = await work.supplier_invoice(supplier, total=9028, status=status)
    await work.supplier_invoice(supplier, total=2000)
    await work.bank_row(-11028)
    payment = {"supplier_invoice_id": paid, "payment_date": "2026-10-01", "amount": 1}
    await work.insert("supplier_invoice_payments", **payment)
    assert len(await self.sets(work)) == 1
    await work.insert("supplier_invoice_payments", **payment, journal_entry_id=str(uuid4()))
    assert len(await self.sets(work)) == offered

  async def test_proposes_nothing_in_a_direction_whose_pool_came_back_full(self, work: Work, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.pool(work)
    await work.bank_row(-11028)
    monkeypatch.setattr(suggested_matches, "_INVOICE_COMBINATION_POOL_LIMIT", 4)
    assert len(await self.sets(work)) == 1
    monkeypatch.setattr(suggested_matches, "_INVOICE_COMBINATION_POOL_LIMIT", 3)
    assert await self.sets(work) == []

  async def test_every_set_of_many_rows_but_those_with_a_paid_invoice(self, work: Work) -> None:
    """Customer k owes 1000 + k and 1500 + k and paid 2500 + 2k: no other set adds up to any transfer."""
    expected, last = {}, ""
    for k in range(1, 31):
      customer = await work.customer(f"Kund {k}")
      dates = {"invoice_date": "2026-10-01", "due_date": "2026-10-31"}
      first, last = await work.owed(customer, str(1000 + k), 1000 + k, **dates), await work.owed(customer, str(5000 + k), 1500 + k, **dates)
      expected[await work.bank_row(2500 + 2 * k, "2026-10-20")] = {first, last}
    await work.insert("invoice_payments", invoice_id=last, payment_date="2026-10-02", amount=1, journal_entry_id=str(uuid4()))
    expected.popitem()
    found = {match["transaction_id"]: {a["invoice_id"] for a in match["allocations"]} for match in await self.sets(work, 200)}
    assert found == expected
    assert len(await self.sets(work, 5)) == 5

  @pytest.mark.parametrize("needle", ["FROM supplier_invoices", "FROM transactions", "FROM invoice_payments"])
  async def test_a_failed_read_lists_nothing_and_names_the_company(self, work: Work, worklist_log: LogLines, needle: str) -> None:
    await self.pool(work)
    await work.bank_row(-11028)
    async with work.unreadable(needle):
      assert await self.sets(work) == []
    [(message, fields)] = worklist_log.errors
    assert message == "worklist listInvoiceCombinationSuggestions failed"
    assert fields["companyId"] == str(work.company_id)
