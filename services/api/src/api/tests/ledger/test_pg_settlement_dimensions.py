"""Port of tests/pg/settlement-dimensions.pg.test.ts: the dimension tagging of the settlement writers
(20260928201000_coerce_dimensions_bag, 20260928201100_match_batch_allocate_document_dimensions,
20260928201200_link_voucher_rpcs_document_dimensions).

The payment path stamps the settled invoice's default_dimensions on every leg of the payment verifikat, FX and öre lines
included, and these writers must follow the same rule:
- a line that belongs to one document carries that document's bag;
- a line aggregating several documents (the batch's bank leg) carries a bag only when every document shares the
  identical bag;
- an untagged document books exactly the lines it booked before, with {}.

Translated:
- coerce_dimensions_bag was the SQL twin of the TS coerceDimensionsBag. Both are now the one Python function
  api.dimensions.resolver.coerce_dimensions_bag (the SQL function is a python_service row that moved with its
  callers), so 'agrees with the TypeScript function' checks it against what the TS returned for each input, recorded
  with docs/port/tools/parity/run.mjs (src/lib/bookkeeping/dimension-resolver.ts coerceDimensionsBag at Accounted
  b0b481b9), and keeps the SQL twin's `?? {}`.
- needs_stub: match_batch_allocate (reconciliation), link_invoice_to_voucher (invoicing) and
  link_supplier_invoice_to_voucher (purchasing) are python_service RPCs, PortStubs until their owners port them
  (PLAN 4.10). match_batch_allocate resolved its actor from auth.uid(), so it runs under `as_user` (the TS's JWT claims
  and SET ROLE authenticated); the link RPCs run as the trusted server caller. Every test is the session fixture's one
  rolled-back transaction, as the TS's inRolledBackTransaction was.
- The posted payment voucher the link cases settle against was booked through commit_journal_entry (bookkeeping's
  engine commit, a PortStub here); it is posted the way the pg fixtures post (draft, lines, then posted), which is all
  the cases need of it.
"""

import json
from datetime import date
from decimal import Decimal
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.journal_rpc import commit_journal_entry
from api.dimensions.resolver import coerce_dimensions_bag
from api.invoices.service import link_invoice_to_voucher
from api.reconciliation.service import match_batch_allocate
from api.supplier_invoices.service import link_supplier_invoice_to_voucher
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_draft_journal_entry, insert_lines, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Bag = dict[str, str]

_seq = count(1)


def next_seq() -> int:
  return next(_seq)


async def seed_tenant(session: AsyncSession) -> Seeded:
  return await seed_company(session)


async def seed_customer_invoice(
  session: AsyncSession,
  seeded: Seeded,
  *,
  total: str | int,
  dims: Bag | dict[str, Any] | None = None,
  currency: str = "SEK",
  exchange_rate: str | int | None = None,
  total_sek: int | None = None,
) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO customers (id, user_id, company_id, name, customer_type, country)
      VALUES (:id, :u, :c, 'Kund AB', 'swedish_business', 'SE')
    """),
    {"id": customer_id, "u": seeded.user_id, "c": seeded.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         status, currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         paid_amount, remaining_amount, vat_treatment, vat_rate, default_dimensions)
      VALUES (:id, :u, :c, :customer, :number, '2026-04-01', '2026-05-01', 'sent', :currency, :rate,
              :total, 0, :total, :total_sek, 0, :total, 'standard_25', 25, CAST(:dims AS jsonb))
    """),
    {
      "id": invoice_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "customer": customer_id,
      "number": f"F-{next_seq()}",
      "currency": currency,
      "rate": None if exchange_rate is None else Decimal(str(exchange_rate)),
      "total": Decimal(str(total)),
      "total_sek": None if total_sek is None else Decimal(total_sek),
      "dims": json.dumps(dims or {}),
    },
  )
  return invoice_id


async def seed_supplier_invoice(
  session: AsyncSession, seeded: Seeded, *, total: str | int, dims: Bag | None = None, currency: str = "SEK", exchange_rate: str | int | None = None
) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, :currency)
    """),
    {"id": supplier_id, "u": seeded.user_id, "c": seeded.company_id, "currency": currency},
  )
  invoice_id = uuid4()
  arrival = next_seq()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note, default_dimensions)
      VALUES (:id, :u, :c, :supplier, :arrival, :number, '2026-04-01', '2026-05-01', '2026-04-01', 'approved',
              :currency, :rate, :total, 0, :total, 0, :total, 'standard_25', false, false, CAST(:dims AS jsonb))
    """),
    {
      "id": invoice_id,
      "u": seeded.user_id,
      "c": seeded.company_id,
      "supplier": supplier_id,
      "arrival": arrival,
      "number": f"LF-{arrival}",
      "currency": currency,
      "rate": None if exchange_rate is None else Decimal(str(exchange_rate)),
      "total": Decimal(str(total)),
      "dims": json.dumps(dims or {}),
    },
  )
  return invoice_id


async def seed_transaction(session: AsyncSession, seeded: Seeded, amount: int) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
      VALUES (:id, :u, :c, '2026-05-05', 'Bank', :amount, 'SEK', 'uncategorized')
    """),
    {"id": tx_id, "u": seeded.user_id, "c": seeded.company_id, "amount": amount},
  )
  return tx_id


async def seed_sek_voucher(session: AsyncSession, seeded: Seeded, *, debit_account: str, credit_account: str, amount: int) -> UUID:
  """A posted two-line payment voucher in plain SEK, as a bank import books it: a draft committed through
  commit_journal_entry, so the voucher number comes from the sequence (as seedSekVoucher did)."""
  entry_id = await insert_draft_journal_entry(session, seeded, entry_date=date(2026, 5, 5), description="Betalning")
  await insert_lines(session, entry_id, (Line(debit_account, debit_amount=Decimal(amount)), Line(credit_account, credit_amount=Decimal(amount))))
  await commit_journal_entry(session, seeded.company_id, entry_id)
  return entry_id


async def allocate_as_member(session: AsyncSession, seeded: Seeded, tx_id: UUID, allocations: list[dict[str, Any]]) -> dict[str, Any]:
  """match_batch_allocate resolves its actor from auth.uid(): call it as the member."""
  async with as_user(session, seeded.user_id, seeded.company_id):
    return await match_batch_allocate(session, tx_id, allocations, seeded.company_id)


async def lines_of(session: AsyncSession, journal_entry_id: Any) -> list[dict[str, Any]]:
  rows = (
    (
      await session.execute(
        text("""
          SELECT account_number, debit_amount, credit_amount, dimensions, project, cost_center
          FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order
        """),
        {"e": journal_entry_id},
      )
    )
    .mappings()
    .all()
  )
  return [
    {
      "account_number": r["account_number"],
      "debit": float(r["debit_amount"]),
      "credit": float(r["credit_amount"]),
      "dimensions": r["dimensions"],
      "project": r["project"],
      "cost_center": r["cost_center"],
    }
    for r in rows
  ]


def assert_balanced(lines: list[dict[str, Any]]) -> None:
  debit = round(sum(Decimal(str(line["debit"])) for line in lines), 2)
  credit = round(sum(Decimal(str(line["credit"])) for line in lines), 2)
  assert debit == credit
  assert debit > 0


P1: Bag = {"6": "P1", "1": "KS1"}
P2: Bag = {"6": "P2"}

# (input, what the TS coerceDimensionsBag returned): None is the TS's undefined.
COERCE_CASES: list[tuple[Any, Bag | None]] = [
  ({"6": "P1", "1": "KS01"}, {"1": "KS01", "6": "P1"}),
  ({}, None),
  ({"6": " P1 ", "1": "   "}, {"6": "P1"}),
  ({"06": "P1"}, None),
  ({"abc": "P1", "6": "P2"}, None),
  ({"6": ""}, None),
  ({"6": 7}, None),
  ({"6": 'has"quote'}, None),
  ({"6": "a" * 40}, {"6": "a" * 40}),
  ({"6": "a" * 41}, None),
  ({"20": "X"}, {"20": "X"}),
  (["6", "P1"], None),
  (None, None),
]


class TestCoerceDimensionsBag:
  """'coerce_dimensions_bag: the SQL twin of coerceDimensionsBag'."""

  @pytest.mark.parametrize(("bag", "ts_result"), COERCE_CASES, ids=[json.dumps(c[0]) for c in COERCE_CASES])
  async def test_agrees_with_the_typescript_function(self, bag: Any, ts_result: Bag | None) -> None:
    assert (coerce_dimensions_bag(bag) or {}) == (ts_result or {})


@pytest.mark.needs_stub("api.reconciliation.service.match_batch_allocate")
class TestMatchBatchAllocateSettlementLinesCarryTheSettledDocumentDimensions:
  async def test_tags_the_1510_3740_and_bank_legs_of_a_tagged_customer_invoice_paid_a_whole_krona_short(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    invoice_id = await seed_customer_invoice(session, seeded, total="1000.4", dims=P1)
    tx_id = await seed_transaction(session, seeded, 1000)

    result = await allocate_as_member(session, seeded, tx_id, [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 1000}])
    assert result["ok"] is True

    lines = await lines_of(session, result["journal_entry_id"])
    assert_balanced(lines)
    assert [[line["account_number"], line["debit"], line["credit"]] for line in lines] == [
      ["1510", 0, 1000.4],
      ["3740", 0.4, 0],
      ["1930", 1000, 0],
    ]
    for line in lines:
      assert line["dimensions"] == P1
      assert line["project"] == "P1"
      assert line["cost_center"] == "KS1"

  async def test_tags_the_kursvinst_of_a_tagged_foreign_supplier_invoice_so_it_stays_in_the_project_result(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    # 100 EUR booked at 11.00 = 1 100 kr on 2440; the bank paid 1 080 kr.
    si_id = await seed_supplier_invoice(session, seeded, total=100, currency="EUR", exchange_rate=11, dims=P2)
    tx_id = await seed_transaction(session, seeded, -1080)

    result = await allocate_as_member(session, seeded, tx_id, [{"kind": "supplier_invoice", "supplier_invoice_id": str(si_id), "amount": 1080}])
    assert result["ok"] is True

    lines = await lines_of(session, result["journal_entry_id"])
    assert_balanced(lines)
    assert [[line["account_number"], line["debit"], line["credit"], line["dimensions"]] for line in lines] == [
      ["2440", 1100, 0, P2],
      ["3960", 0, 20, P2],
      ["1930", 0, 1080, P2],
    ]
    assert next(line for line in lines if line["account_number"] == "3960")["project"] == "P2"

  async def test_tags_each_document_line_with_its_own_bag_and_leaves_the_shared_bank_leg_untagged_when_the_bags_differ(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    si1 = await seed_supplier_invoice(session, seeded, total=2000, dims=P1)
    si2 = await seed_supplier_invoice(session, seeded, total="3000.3", dims=P2)
    tx_id = await seed_transaction(session, seeded, -5000)

    result = await allocate_as_member(
      session,
      seeded,
      tx_id,
      [
        {"kind": "supplier_invoice", "supplier_invoice_id": str(si1), "amount": 2000},
        {"kind": "supplier_invoice", "supplier_invoice_id": str(si2), "amount": 3000},
      ],
    )
    assert result["ok"] is True

    lines = await lines_of(session, result["journal_entry_id"])
    assert_balanced(lines)
    bank = [line for line in lines if line["account_number"] == "1930"]
    assert len(bank) == 1
    assert bank[0]["credit"] == 5000
    assert bank[0]["dimensions"] == {}
    assert bank[0]["project"] is None

    # si2's öre residual (3740) is a P&L line of that one document: it carries P2, never P1 and never the bank leg's
    # empty bag.
    per_document = [line for line in lines if line["account_number"] != "1930"]
    assert len(per_document) == 3
    assert [[line["account_number"], line["debit"], line["credit"]] for line in lines if line["dimensions"] == P1] == [["2440", 2000, 0]]
    assert [[line["account_number"], line["debit"], line["credit"]] for line in per_document if line["project"] == "P2"] == [
      ["2440", 3000.3, 0],
      ["3740", 0, 0.3],
    ]

  async def test_tags_the_bank_leg_when_every_settled_document_shares_the_identical_bag(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    i1 = await seed_customer_invoice(session, seeded, total=400, dims=P1)
    # Same bag, stored with its keys the other way round and a padded value: equality is on the normalized bag, not
    # the stored text.
    i2 = await seed_customer_invoice(session, seeded, total=600, dims={"1": "KS1", "6": " P1 "})
    tx_id = await seed_transaction(session, seeded, 1000)

    result = await allocate_as_member(
      session,
      seeded,
      tx_id,
      [
        {"kind": "customer_invoice", "invoice_id": str(i1), "amount": 400},
        {"kind": "customer_invoice", "invoice_id": str(i2), "amount": 600},
      ],
    )
    assert result["ok"] is True

    lines = await lines_of(session, result["journal_entry_id"])
    assert_balanced(lines)
    assert len(lines) == 3
    for line in lines:
      assert line["dimensions"] == P1

  async def test_leaves_the_bank_leg_untagged_when_a_tagged_and_an_untagged_document_share_it(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    tagged = await seed_supplier_invoice(session, seeded, total=100, dims=P1)
    untagged = await seed_supplier_invoice(session, seeded, total=200)
    tx_id = await seed_transaction(session, seeded, -300)

    result = await allocate_as_member(
      session,
      seeded,
      tx_id,
      [
        {"kind": "supplier_invoice", "supplier_invoice_id": str(tagged), "amount": 100},
        {"kind": "supplier_invoice", "supplier_invoice_id": str(untagged), "amount": 200},
      ],
    )
    assert result["ok"] is True

    lines = await lines_of(session, result["journal_entry_id"])
    assert_balanced(lines)
    rows = [[line["account_number"], line["debit"], line["credit"], line["dimensions"]] for line in lines]
    for expected in (["2440", 100, 0, P1], ["2440", 200, 0, {}], ["1930", 0, 300, {}]):
      assert expected in rows
    assert len(lines) == 3

  async def test_books_an_untagged_document_exactly_as_before_with_the_same_lines_and_empty_bags(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    si_id = await seed_supplier_invoice(session, seeded, total=100, currency="EUR", exchange_rate=11)
    tx_id = await seed_transaction(session, seeded, -1120)

    result = await allocate_as_member(session, seeded, tx_id, [{"kind": "supplier_invoice", "supplier_invoice_id": str(si_id), "amount": 1120}])
    assert result["ok"] is True

    assert await lines_of(session, result["journal_entry_id"]) == [
      {"account_number": "2440", "debit": 1100, "credit": 0, "dimensions": {}, "project": None, "cost_center": None},
      {"account_number": "7960", "debit": 20, "credit": 0, "dimensions": {}, "project": None, "cost_center": None},
      {"account_number": "1930", "debit": 0, "credit": 1120, "dimensions": {}, "project": None, "cost_center": None},
    ]

  async def test_books_a_document_whose_stored_bag_is_invalid_untagged_as_the_typescript_path_does(self, session: AsyncSession) -> None:
    seeded = await seed_tenant(session)
    invoice_id = await seed_customer_invoice(session, seeded, total=500, dims={"6": "P1", "projekt": "X"})
    tx_id = await seed_transaction(session, seeded, 500)

    result = await allocate_as_member(session, seeded, tx_id, [{"kind": "customer_invoice", "invoice_id": str(invoice_id), "amount": 500}])
    assert result["ok"] is True
    lines = await lines_of(session, result["journal_entry_id"])
    assert [line["dimensions"] for line in lines] == [{}, {}]


class TestLinkInvoiceToVoucherFxResidualCarriesTheInvoiceDimensions:
  @pytest.mark.parametrize(
    ("dims", "bank_sek", "expected"),
    [
      pytest.param(P1, 11200, [["7960", 300, 0], ["1510", 0, 300]], id="a tagged invoice (loss)"),
      pytest.param(P2, 11800, [["1510", 300, 0], ["3960", 0, 300]], id="a tagged invoice (gain)"),
      pytest.param({}, 11200, [["7960", 300, 0], ["1510", 0, 300]], id="an untagged invoice, exactly as before"),
    ],
  )
  async def test_fx_residual(self, session: AsyncSession, dims: Bag, bank_sek: int, expected: list[list[Any]]) -> None:
    seeded = await seed_tenant(session)
    # 1 000 EUR booked at 11.50 = 11 500 kr on 1510.
    invoice_id = await seed_customer_invoice(session, seeded, total=1000, currency="EUR", exchange_rate="11.5", total_sek=11500, dims=dict(dims))
    voucher_id = await seed_sek_voucher(session, seeded, debit_account="1930", credit_account="1510", amount=bank_sek)

    result = await link_invoice_to_voucher(session, invoice_id, voucher_id, seeded.user_id, seeded.company_id, None)
    assert result["ok"] is True
    assert result["fx_journal_entry_id"]

    lines = await lines_of(session, result["fx_journal_entry_id"])
    assert_balanced(lines)
    assert [[line["account_number"], line["debit"], line["credit"]] for line in lines] == expected
    for line in lines:
      assert line["dimensions"] == dims
      assert line["project"] == dims.get("6")
    # The linked voucher is posted and immutable: its lines stay as booked.
    for line in await lines_of(session, voucher_id):
      assert line["dimensions"] == {}


@pytest.mark.needs_stub("api.supplier_invoices.service.link_supplier_invoice_to_voucher")
class TestLinkSupplierInvoiceToVoucherFxResidualCarriesTheInvoiceDimensions:
  @pytest.mark.parametrize(
    ("dims", "bank_sek", "expected"),
    [
      pytest.param(P1, 1080, [["2440", 20, 0], ["3960", 0, 20]], id="a tagged invoice (gain)"),
      pytest.param(P2, 1120, [["7960", 20, 0], ["2440", 0, 20]], id="a tagged invoice (loss)"),
      pytest.param({}, 1080, [["2440", 20, 0], ["3960", 0, 20]], id="an untagged invoice, exactly as before"),
    ],
  )
  async def test_fx_residual(self, session: AsyncSession, dims: Bag, bank_sek: int, expected: list[list[Any]]) -> None:
    seeded = await seed_tenant(session)
    # 100 EUR booked at 11.00 = 1 100 kr on 2440.
    supplier_invoice_id = await seed_supplier_invoice(session, seeded, total=100, currency="EUR", exchange_rate=11, dims=dict(dims))
    voucher_id = await seed_sek_voucher(session, seeded, debit_account="2440", credit_account="1930", amount=bank_sek)

    result = await link_supplier_invoice_to_voucher(session, supplier_invoice_id, voucher_id, seeded.user_id, seeded.company_id, None)
    assert result["ok"] is True
    assert result["fx_journal_entry_id"]

    lines = await lines_of(session, result["fx_journal_entry_id"])
    assert_balanced(lines)
    assert [[line["account_number"], line["debit"], line["credit"]] for line in lines] == expected
    for line in lines:
      assert line["dimensions"] == dims
