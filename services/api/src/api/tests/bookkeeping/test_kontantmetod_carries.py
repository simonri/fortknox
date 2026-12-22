"""The per-invoice årsomföring cases (#3440) of src/lib/core/bookkeeping/__tests__/kontantmetod-cutoff.test.ts that read
the reskontra, against the database: collectKontantmetodCutoff per invoice, what was paid after period end before the
cut-off posted, the legacy-covered invoices, assessKontantmetodCutoff, previewPaidBeforePostingCorrections and
Skatteverket's share under the two steps. The pure cases are in test_kontantmetod_cutoff.py, the collector's figures in
test_kontantmetod_collect.py, the writer in test_kontantmetod_post_carries.py.

The TS answered every read from a table stand-in. Here the same tables are rows: seeded with the triggers and foreign
keys off (session_replication_role), since several cases need a state no flow writes (an invoice linked to a verifikat
that is not there, a posted entry without lines). An id is the uuid5 of the TS's name, so 'inv-1' stays readable; uuid
order is not the TS's order, so lists compare sorted.

All wait for kontantmetod-cutoff.ts at the pin (bookkeeping.delta.27, behind_pin), except the one that holds the legacy
statuses.
"""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
import pytest_asyncio
from api.bookkeeping import kontantmetod_cutoff
from api.bookkeeping.kontantmetod_cutoff import build_cutoff_lines, reverse_lines
from api.money import round_ore_double
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.bookkeeping.test_kontantmetod_collect import Markers, company, receivable
from api.tests.bookkeeping.test_kontantmetod_cutoff import C_CUSTOMER, E_CUSTOMER, cr, dr, shape
from api.tests.bookkeeping.year_end_fakes import install_year_end_fakes
from api.tests.fixtures.pg import Seeded
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# The head module, untyped: the port at the previous pin has none of the per-invoice names.
cutoff: Any = kontantmetod_cutoff

per_invoice_at_pin = behind_pin("files", "src/lib/core/bookkeeping/kontantmetod-cutoff.ts", "one carry verifikat per invoice, no vändning (#3440)")

START, END = "2026-01-01", "2026-12-31"
PAID_ON = date(2027, 1, 14)
CLEARING = [dr("1930", 1250), cr("1510", 1250)]
REVENUE = [dr("1930", 1250), cr("3001", 1000), cr("2611", 250)]
ROT = {"subtotal": 10000, "total": 12500, "vat_amount": 2500, "deduction_total": 3750}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  install_year_end_fakes(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)


def uid(name: str) -> str:
  return str(uuid5(NAMESPACE_URL, name))


class Books:
  """cashTables(): customer invoice F-1 (1 000 + 250 moms) and supplier invoice L-1 (400 + 100), both open on
  2026-12-31 and unlinked. `id`-like values name rows: they are stored as uid(name)."""

  def __init__(self, session: AsyncSession, s: Seeded, fp2: UUID) -> None:
    self.session, self.s, self.fp2, self.numbers = session, s, fp2, 100

  async def put(self, table: str, **cols: Any) -> None:
    names = [n for n, v in cols.items() if v is not None]
    values = {n: uid(v) if isinstance(v, str) and (n == "id" or n.endswith("_id")) else v for n, v in cols.items() if v is not None}
    await self.session.execute(text(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join(':' + n for n in names)})"), values)

  @property
  def owner(self) -> dict[str, Any]:
    return {"user_id": self.s.user_id, "company_id": self.s.company_id}

  async def customer_invoice(self, name: str = "inv-1", *, items: list[dict[str, Any]] | None = None, **over: Any) -> None:
    row = {
      "id": name,
      **self.owner,
      "customer_id": "customer",
      "invoice_number": "F-1",
      "invoice_date": date(2026, 11, 15),
      "due_date": date(2026, 12, 15),
      "status": "sent",
      "currency": "SEK",
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "vat_treatment": "standard_25",
      "document_type": "invoice",
      "paid_amount": 0,
      "remaining_amount": 1250,
      **over,
    }
    await self.put("invoices", **row)
    for index, item in enumerate(
      items if items is not None else [{"unit_price": row["subtotal"], "line_total": row["subtotal"], "vat_amount": row["vat_amount"]}]
    ):
      await self.put("invoice_items", invoice_id=name, sort_order=index, description="Konsulttjänst", quantity=1, unit="st", vat_rate=25, **item)

  async def supplier_invoice(self, name: str = "si-1", *, items: list[dict[str, Any]] | None = None, **over: Any) -> None:
    await self.put(
      "supplier_invoices",
      **{
        "id": name,
        **self.owner,
        "supplier_id": "supplier",
        "supplier_invoice_number": "L-1",
        "arrival_number": 7,
        "invoice_date": date(2026, 11, 20),
        "due_date": date(2026, 12, 20),
        "status": "registered",
        "currency": "SEK",
        "subtotal": 400,
        "vat_amount": 100,
        "total": 500,
        "remaining_amount": 500,
        "reverse_charge": False,
        "is_credit_note": False,
        "vat_treatment": "standard_25",
        **over,
      },
    )
    for index, item in enumerate(items if items is not None else [{"line_total": 400, "vat_amount": 100, "account_number": "6110"}]):
      await self.put(
        "supplier_invoice_items",
        **{"supplier_invoice_id": name, "sort_order": index, "description": "Rad", "quantity": 1, "unit": "st", "unit_price": 400, "vat_rate": 0.25, **item},
      )

  async def customer_payment(self, name: str = "pay-1", **over: Any) -> None:
    row = {"id": name, **self.owner, "invoice_id": "inv-1", "amount": 1250, "payment_date": PAID_ON, "journal_entry_id": "je-cash", **over}
    await self.put("invoice_payments", **row)

  async def supplier_payment(self, name: str = "sp-1", **over: Any) -> None:
    row = {"id": name, **self.owner, "supplier_invoice_id": "si-1", "amount": 500, "payment_date": date(2027, 1, 20), "journal_entry_id": "je-scash", **over}
    await self.put("supplier_invoice_payments", **row)

  async def entry(self, name: str = "je-cash", lines: list[dict[str, Any]] | None = None, **over: Any) -> None:
    """The generated kontantmetod cash verifikat of inv-1, unless told otherwise."""
    self.numbers += 1
    row = {
      "id": name,
      **self.owner,
      "status": "posted",
      "source_type": "invoice_cash_payment",
      "source_id": "inv-1",
      "entry_date": PAID_ON,
      "description": "Kontantbetalning",
      "voucher_series": "A",
      "voucher_number": self.numbers,
      **over,
    }
    row.setdefault("fiscal_period_id", self.fp2 if row["entry_date"] > date(2026, 12, 31) else self.s.fiscal_period_id)
    await self.put("journal_entries", **row)
    for index, line in enumerate(lines or []):
      await self.put("journal_entry_lines", journal_entry_id=name, sort_order=index, **line)

  async def marker(self, kind: str, entry: str, period: UUID | str | None = None, **refs: Any) -> None:
    await self.put(
      "kontantmetod_cutoff_entries",
      company_id=self.s.company_id,
      kind=kind,
      fiscal_period_id=period or self.s.fiscal_period_id,
      journal_entry_id=entry,
      **refs,
    )

  async def paid(self, **invoice: Any) -> None:
    """inv-1 as the payment of 2027-01-14 left it: settled now, open on period end."""
    await self.customer_invoice(status="paid", paid_amount=1250, remaining_amount=0, **invoice)
    await self.supplier_invoice()

  async def collect(self, **options: Any) -> Any:
    return await cutoff.collect_kontantmetod_cutoff(self.session, self.s.company_id, START, END, **options)

  async def assess(self, next_period: UUID | None = None, **options: Any) -> Any:
    period = {"id": str(self.s.fiscal_period_id), "period_start": START, "period_end": END}
    return await cutoff.assess_kontantmetod_cutoff(
      self.session, self.s.company_id, period, None if next_period is None else str(next_period), "aktiebolag", **options
    )


@pytest_asyncio.fixture
async def books(session: AsyncSession) -> AsyncIterator[Books]:
  s, fp2 = await company(session)
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  b = Books(session, s, fp2)
  await b.put("customers", id="customer", **b.owner, name="Kund AB")
  await b.put("suppliers", id="supplier", **b.owner, name="Lev AB", supplier_type="swedish_business")
  yield b


def carried(result: Any) -> set[tuple[str, str]]:
  return {(doc["side"], doc["invoice"]["id"]) for doc in result.carries}


def live(side: str, invoice: str, entry: str, reference: str) -> dict[str, Any]:
  carries: dict[str, Any] = {"customer": {}, "supplier": {}}
  carries[side][uid(invoice)] = cutoff.LiveCarry(entry_id=uid(entry), reference=reference)
  return carries


CUSTOMER_1, SUPPLIER_1 = ("customer", uid("inv-1")), ("supplier", uid("si-1"))


@per_invoice_at_pin
class TestCollectPerInvoice:
  async def test_carries_each_unlinked_open_invoice_with_its_full_row_and_items(self, books: Books) -> None:
    await books.customer_invoice()
    await books.supplier_invoice()
    result = await books.collect()
    assert carried(result) == {CUSTOMER_1, SUPPLIER_1}
    assert len(result.carries) == 2
    [customer] = [d for d in result.carries if d["side"] == "customer"]
    assert (float(customer["outstandingOwn"]), customer["reference"], customer["creditNote"]) == (1250, "F-1", False)
    assert len(customer["invoice"]["items"]) == 1
    [supplier] = [d for d in result.carries if d["side"] == "supplier"]
    assert (float(supplier["outstandingOwn"]), float(supplier["totalOwn"]), supplier["supplierType"]) == (500, 500, "swedish_business")

  async def test_never_carries_an_invoice_that_is_linked_to_a_verifikat(self, books: Books) -> None:
    # An invoice booked at issue before a switch to kontantmetoden, or carried by an earlier run, sits on 1510 / 2440
    # already: carrying it again books it twice (the method-switch double carry).
    await books.customer_invoice(journal_entry_id="je-reg")
    await books.supplier_invoice(registration_journal_entry_id="je-sreg")
    result = await books.collect()
    assert (result.carries, result.receivables) == ([], [])
    # Legacy mode still reads every invoice, exactly as the legacy cut-off did.
    legacy = await books.collect(mode="legacy")
    assert [r.id for r in legacy.receivables] == [uid("inv-1")]
    assert [p.id for p in legacy.payables] == [uid("si-1")]
    assert legacy.carries == []

  async def test_names_an_open_supplier_invoice_with_no_rows_instead_of_carrying_it(self, books: Books) -> None:
    # A provider migration imports a supplier invoice as its header when the source has no rows (Bokio, crm#1712): its
    # carry would book 2440 against nothing.
    await books.customer_invoice()
    await books.supplier_invoice(items=[], supplier_invoice_number=None, subtotal=500, vat_amount=0)
    result = await books.collect()
    assert result.rowless_supplier_invoices == ["ankomstnr 7"]
    assert carried(result) == {CUSTOMER_1}
    # Legacy mode reads the header total as before and lists nothing.
    legacy = await books.collect(mode="legacy")
    assert legacy.rowless_supplier_invoices == []
    assert [p.id for p in legacy.payables] == [uid("si-1")]

  async def test_does_not_list_a_supplier_invoice_with_no_rows_that_was_paid_by_period_end(self, books: Books) -> None:
    await books.customer_invoice()
    await books.supplier_invoice(items=[], status="paid", remaining_amount=0)
    await books.supplier_payment(payment_date=date(2026, 12, 1))
    result = await books.collect()
    assert result.rowless_supplier_invoices == []
    assert carried(result) == {CUSTOMER_1}

  @pytest.mark.parametrize("credited", [1250, 250])
  async def test_skips_a_credit_note_and_its_original_that_net_to_nothing_keeps_a_partial_credit(self, books: Books, credited: int) -> None:
    await books.customer_invoice()
    await books.customer_invoice(
      "cn-1",
      invoice_number="K-1",
      invoice_date=date(2026, 12, 10),
      subtotal=-credited * 0.8,
      vat_amount=-credited * 0.2,
      total=-credited,
      remaining_amount=0,
      credited_invoice_id="inv-1",
    )
    result = await books.collect()
    docs = {d["invoice"]["id"]: (float(d["outstandingOwn"]), d["creditNote"]) for d in result.carries}
    assert docs == ({} if credited == 1250 else {uid("cn-1"): (-250, True), uid("inv-1"): (1250, False)})

  async def test_refuses_to_carry_a_rot_invoice_with_anything_paid_in_the_closed_year(self, books: Books) -> None:
    await books.customer_invoice(**ROT, paid_amount=4000, status="partially_paid")
    await books.customer_payment(amount=4000, payment_date=date(2026, 12, 1))
    result = await books.collect()
    assert result.rot_partial_manual == ["F-1"]
    assert result.carries == []
    # Open customer share 8750 - 4000 = 4750 (of 8750); Skatteverket's share of the open part only: 3750 * 4750 / 8750.
    assert result.rot_partial_manual_invoices == [
      cutoff.RotPartialManualInvoice(
        invoice_id=uid("inv-1"),
        reference="F-1",
        credit_note=False,
        open_customer_share_sek=4750,
        open_deduction_sek=round_ore_double(3750 * 4750 / 8750),
        open_part_has_vat=True,
      )
    ]

  async def test_carries_an_unpaid_rot_invoice_at_its_customer_share(self, books: Books) -> None:
    # 1513 comes from the builder.
    await books.customer_invoice(**ROT)
    result = await books.collect()
    [doc] = result.carries
    assert (doc["side"], float(doc["outstandingOwn"]), float(doc["customerShareOwn"])) == ("customer", 8750, 8750)
    assert result.rot_partial_manual == []

  @pytest.mark.parametrize("status", ["overdue", "disputed"])
  async def test_carries_an_overdue_or_disputed_supplier_invoice_still_owed_on_period_end(self, books: Books, status: str) -> None:
    await books.supplier_invoice(status=status)
    assert carried(await books.collect()) == {SUPPLIER_1}

  async def test_keeps_the_legacy_collection_on_the_statuses_a_legacy_cut_off_was_judged_by(self, books: Books) -> None:
    await books.supplier_invoice(status="overdue")
    assert (await books.collect(mode="legacy")).payables == []


@per_invoice_at_pin
class TestPaidAfterPeriodEndBeforeTheCutOffPosts:
  """Edge case 1."""

  CARRIED = ("customer", "inv-1", "je-carry", "F-1")

  async def test_lists_a_generated_cash_verifikat_that_settles_only_this_invoice(self, books: Books) -> None:
    await books.paid()
    await books.customer_payment()
    await books.entry()
    result = await books.collect()
    # Still open on period end: carried, and its cash verifikat corrected.
    assert CUSTOMER_1 in carried(result)
    assert result.paid_before_posting == [
      cutoff.PaidBeforePosting(
        side="customer",
        invoice_id=uid("inv-1"),
        reference="F-1",
        entry_id=uid("je-cash"),
        entry_date="2027-01-14",
        payment_row_id=uid("pay-1"),
        payment_amount=1250,
        carry_entry_id=None,
      )
    ]
    assert result.paid_before_posting_manual == []

  async def test_lists_a_supplier_cash_verifikat_the_same_way(self, books: Books) -> None:
    await books.supplier_invoice()
    await books.supplier_payment()
    await books.entry("je-scash", source_type="supplier_invoice_cash_payment", source_id="si-1", entry_date=date(2027, 1, 20))
    [item] = (await books.collect()).paid_before_posting
    assert (item.side, item.invoice_id, item.entry_id, item.payment_row_id) == ("supplier", uid("si-1"), uid("je-scash"), uid("sp-1"))

  async def test_sends_a_verifikat_shared_with_another_invoice_to_the_manual_list(self, books: Books) -> None:
    await books.paid()
    await books.customer_payment()
    await books.customer_payment("pay-2", invoice_id="inv-other")
    await books.entry()
    result = await books.collect()
    assert result.paid_before_posting == []
    [item] = result.paid_before_posting_manual
    assert (item.invoice_id, item.entry_id, item.reason) == (uid("inv-1"), uid("je-cash"), "shared_verifikat")

  # The TS's 'sie_import' is `import` in the journal_entries CHECK.
  @pytest.mark.parametrize("source_type", ["manual", "import"])
  async def test_sends_a_manual_or_sie_voucher_to_the_manual_list(self, books: Books, source_type: str) -> None:
    await books.paid()
    await books.customer_payment()
    await books.entry(source_type=source_type, source_id=None)
    result = await books.collect()
    assert result.paid_before_posting == []
    assert [i.reason for i in result.paid_before_posting_manual] == ["not_generated_cash_entry"]

  async def test_sends_a_payment_row_without_a_verifikat_to_the_manual_list(self, books: Books) -> None:
    await books.paid()
    await books.customer_payment(journal_entry_id=None)
    result = await books.collect()
    assert [(i.reason, i.entry_id) for i in result.paid_before_posting_manual] == [("no_verifikat", None)]

  async def test_lists_nothing_once_the_cash_verifikat_is_corrected(self, books: Books) -> None:
    await books.paid()
    await books.customer_payment()
    await books.entry(status="reversed")
    result = await books.collect()
    assert (result.paid_before_posting, result.paid_before_posting_manual) == ([], [])

  async def test_ignores_a_payment_on_or_before_period_end(self, books: Books) -> None:
    # It closed the invoice in the year.
    await books.paid()
    await books.customer_payment(payment_date=date(2026, 12, 20))
    await books.entry(entry_date=date(2026, 12, 20))
    result = await books.collect()
    assert result.paid_before_posting == []
    assert CUSTOMER_1 not in carried(result)

  async def test_resumes_an_already_carried_invoice_whose_cash_verifikat_is_still_uncorrected(self, books: Books) -> None:
    await books.paid(journal_entry_id="je-carry")
    await books.customer_payment()
    await books.entry()
    result = await books.collect(live_carries=live(*self.CARRIED))
    assert CUSTOMER_1 not in carried(result)
    assert [(i.invoice_id, i.entry_id, i.carry_entry_id) for i in result.paid_before_posting] == [(uid("inv-1"), uid("je-cash"), uid("je-carry"))]

  async def test_leaves_a_carried_invoice_cleared_against_1510_alone(self, books: Books) -> None:
    await books.paid(journal_entry_id="je-carry")
    await books.customer_payment()
    await books.entry(source_type="invoice_paid", lines=CLEARING)
    result = await books.collect(live_carries=live(*self.CARRIED))
    assert (result.paid_before_posting, result.paid_before_posting_manual) == ([], [])

  @pytest.mark.parametrize("source_type", ["manual", "import", "invoice_paid", "bank_transaction"])
  async def test_keeps_a_manual_revenue_and_moms_voucher_of_a_carried_invoice_on_the_manual_list(self, books: Books, source_type: str) -> None:
    # Review of #3440: a verifikat not generated by the cash door was dropped by its source_type once the carry was
    # live, so a manual Dr 1930 / Cr 3001 / Cr 2611 declared the moms again and readiness said complete. It is judged
    # by its lines.
    await books.paid(journal_entry_id="je-carry")
    await books.customer_payment()
    await books.entry(source_type=source_type, source_id=None, lines=REVENUE)
    result = await books.collect(live_carries=live(*self.CARRIED))
    assert result.paid_before_posting == []
    [item] = result.paid_before_posting_manual
    assert (item.invoice_id, item.entry_id, item.entry_date, item.reason) == (uid("inv-1"), uid("je-cash"), "2027-01-14", "not_generated_cash_entry")

  @pytest.mark.parametrize("already_carried", [True, False])
  async def test_drops_a_manual_clearing_voucher_carried_or_about_to_be_carried(self, books: Books, already_carried: bool) -> None:
    await books.paid(journal_entry_id="je-carry" if already_carried else None)
    await books.customer_payment()
    await books.entry(source_type="manual", source_id=None, lines=CLEARING)
    result = await books.collect(**({"live_carries": live(*self.CARRIED)} if already_carried else {}))
    assert result.paid_before_posting_manual == []
    assert (CUSTOMER_1 in carried(result)) is not already_carried

  async def test_keeps_a_payment_row_without_a_verifikat_listed_after_the_carry_too(self, books: Books) -> None:
    await books.paid(journal_entry_id="je-carry")
    await books.customer_payment(journal_entry_id=None)
    result = await books.collect(live_carries=live(*self.CARRIED))
    assert [(i.reason, i.entry_id) for i in result.paid_before_posting_manual] == [("no_verifikat", None)]

  @pytest.mark.parametrize(
    ("lines", "listed"),
    [
      ([dr("2440", 500), cr("1930", 500)], []),
      ([dr("6110", 400), dr("2641", 100), cr("1930", 500)], [("supplier", uid("si-1"), "not_generated_cash_entry")]),
    ],
    ids=["clearing", "cost"],
  )
  async def test_judges_a_supplier_payment_voucher_by_its_2440_debit(self, books: Books, lines: list[dict[str, Any]], listed: list[Any]) -> None:
    await books.supplier_invoice(registration_journal_entry_id="je-scarry")
    await books.supplier_payment()
    await books.entry("je-scash", source_type="manual", source_id=None, entry_date=date(2027, 1, 20), lines=lines)
    result = await books.collect(live_carries=live("supplier", "si-1", "je-scarry", "L-1"))
    assert [(i.side, i.invoice_id, i.reason) for i in result.paid_before_posting_manual] == listed

  @pytest.mark.parametrize(("lines", "complete"), [(REVENUE, False), (CLEARING, True)], ids=["revenue and moms", "clearing"])
  async def test_keeps_readiness_incomplete_while_a_carried_invoice_has_a_manual_revenue_and_moms_voucher(
    self, books: Books, lines: list[dict[str, Any]], complete: bool
  ) -> None:
    await books.customer_invoice(status="paid", paid_amount=1250, remaining_amount=0, journal_entry_id="je-carry")
    await books.customer_payment()
    await books.entry("je-carry", source_type="year_end", source_id=None, entry_date=date(2026, 12, 31), lines=C_CUSTOMER)
    await books.marker("receivable_invoice", "je-carry", invoice_id="inv-1")
    await books.entry(source_type="manual", source_id=None, lines=lines)
    result = await books.assess()
    assert result.plans == []
    assert len(result.collection.paid_before_posting_manual) == (0 if complete else 1)
    assert result.complete is complete


@per_invoice_at_pin
class TestLegacyCoveredInvoices:
  """Self-hosted legacy cut-offs."""

  def legacy_2025(self) -> dict[str, Any]:
    return {"legacy_cutoffs": [cutoff.LegacyCutoffRef(fiscal_period_id=uid("fp-2025"), period_end="2025-12-31", receivable=True, payable=False)]}

  async def with_old_invoice(self, books: Books) -> None:
    await books.customer_invoice()
    await books.supplier_invoice()
    await books.customer_invoice("inv-old", invoice_number="F-OLD", invoice_date=date(2025, 11, 1))

  async def test_withholds_an_invoice_a_legacy_cut_off_already_covered(self, books: Books) -> None:
    await self.with_old_invoice(books)
    result = await books.collect(**self.legacy_2025())
    assert [(c.side, c.invoice_id, c.reference, c.legacy_period_end) for c in result.legacy_covered] == [("customer", uid("inv-old"), "F-OLD", "2025-12-31")]
    assert carried(result) == {CUSTOMER_1, SUPPLIER_1}

  async def test_carries_it_once_the_byra_acknowledges_it(self, books: Books) -> None:
    await self.with_old_invoice(books)
    result = await books.collect(**self.legacy_2025(), acknowledged_legacy_invoice_ids=[uid("inv-old")])
    assert result.legacy_covered == []
    assert ("customer", uid("inv-old")) in carried(result)

  async def test_does_not_withhold_the_side_the_legacy_cut_off_did_not_cover(self, books: Books) -> None:
    await books.supplier_invoice("si-old", invoice_date=date(2025, 10, 1))
    result = await books.collect(**self.legacy_2025())
    assert result.legacy_covered == []
    assert carried(result) == {("supplier", uid("si-old"))}


@per_invoice_at_pin
class TestAssessKontantmetodCutoff:
  async def test_plans_one_carry_per_open_invoice(self, books: Books) -> None:
    await books.customer_invoice()
    await books.supplier_invoice()
    result = await books.assess()
    assert (result.mode, result.complete) == ("per_invoice", False)
    assert [(p.side, p.invoice_id, float(p.total)) for p in result.plans] == [("customer", uid("inv-1"), 1250), ("supplier", uid("si-1"), 500)]
    assert result.lines.receivable_lines == []

  async def test_is_complete_only_when_every_list_is_empty(self, books: Books) -> None:
    done = await books.assess()
    assert (done.complete, done.plans) == (True, [])
    # Each list on its own keeps it incomplete.
    await books.customer_invoice(**ROT, paid_amount=1000)
    await books.customer_payment(amount=1000, payment_date=date(2026, 12, 1), journal_entry_id=None)
    rot_only = await books.assess()
    assert (rot_only.plans, rot_only.complete) == ([], False)

  async def test_stays_incomplete_while_a_cash_verifikat_waits_for_its_correction(self, books: Books) -> None:
    await books.customer_invoice(status="paid", paid_amount=1250, journal_entry_id="je-carry")
    await books.customer_payment()
    await books.entry()
    await books.entry("je-carry", source_type="year_end", source_id=None, entry_date=date(2026, 12, 31))
    await books.marker("receivable_invoice", "je-carry", invoice_id="inv-1")
    result = await books.assess()
    assert result.plans == []
    assert [i.carry_entry_id for i in result.collection.paid_before_posting] == [uid("je-carry")]
    assert (result.complete, result.postings.has_any) == (False, True)

  async def test_stays_incomplete_without_raising_while_a_supplier_invoice_has_no_rows(self, books: Books) -> None:
    # crm#1712: the check used to raise "balanserar inte" on such an invoice.
    await books.customer_invoice()
    await books.supplier_invoice(items=[], subtotal=500, vat_amount=0)
    result = await books.assess()
    assert result.collection.rowless_supplier_invoices == ["L-1"]
    assert [p.invoice_id for p in result.plans] == [uid("inv-1")]
    assert result.complete is False

  async def test_judges_a_period_holding_a_posted_legacy_cut_off_with_the_legacy_inspector(self, books: Books) -> None:
    await books.customer_invoice()
    lines = build_cutoff_lines([receivable()], [], "aktiebolag").receivable_lines
    markers = Markers(books.session, books.s, books.fp2)
    ar = await markers.add("receivable", lines)
    ar_rev = await markers.add("receivable_reversal", reverse_lines(lines), next_period=True)
    result = await books.assess(books.fp2)
    assert (result.mode, result.plans, result.complete) == ("legacy", [], True)
    assert (result.postings.complete, result.postings.receivable_entry_id, result.postings.receivable_reversal_id) == (True, ar, ar_rev)

  async def test_withholds_legacy_covered_invoices_at_a_later_year_end_and_carries_them_on_acknowledgement(self, books: Books) -> None:
    await books.customer_invoice("inv-old", invoice_number="F-OLD", invoice_date=date(2025, 11, 1))
    await books.entry("je-2025", source_type="year_end", source_id=None, entry_date=date(2025, 12, 31), fiscal_period_id="fp-2025")
    await books.marker("receivable", "je-2025", "fp-2025")
    withheld = await books.assess()
    assert withheld.mode == "per_invoice"
    assert [(c.fiscal_period_id, c.period_end, c.receivable, c.payable) for c in withheld.legacy_cutoffs] == [(uid("fp-2025"), "2025-12-31", True, False)]
    assert [c.invoice_id for c in withheld.collection.legacy_covered] == [uid("inv-old")]
    assert (withheld.plans, withheld.complete) == ([], False)

    acknowledged = await books.assess(acknowledged_legacy_invoice_ids=[uid("inv-old")])
    assert acknowledged.collection.legacy_covered == []
    assert [p.invoice_id for p in acknowledged.plans] == [uid("inv-old")]

  async def test_fingerprints_the_per_invoice_plans(self, books: Books) -> None:
    await books.customer_invoice()
    await books.supplier_invoice()
    assessment = await books.assess()

    def fingerprint(plans: list[Any]) -> str:
      return cutoff.cutoff_preview_fingerprint(collection=assessment.collection, lines=assessment.lines, entity_type="aktiebolag", period_end=END, plans=plans)

    first, *rest = assessment.plans
    approved = fingerprint(assessment.plans)
    assert fingerprint([*rest, first]) == approved
    changed = replace(first, lines=[{**l, "account_number": "3002"} if l["account_number"] == "3001" else l for l in first.lines])
    assert fingerprint([changed, *rest]) != approved

  @pytest.mark.parametrize("link", [None, "je-manual"])
  async def test_clears_readiness_once_the_manual_carry_is_linked(self, books: Books, link: str | None) -> None:
    # The invoice leaves the collection.
    await books.customer_invoice(**ROT, paid_amount=4000, status="partially_paid", journal_entry_id=link)
    await books.customer_payment(amount=4000, payment_date=date(2026, 12, 1))
    result = await books.assess()
    assert result.collection.rot_partial_manual == ([] if link else ["F-1"])
    assert result.complete is (link is not None)


@per_invoice_at_pin
class TestPreviewPaidBeforePostingCorrections:
  def item(self, **over: Any) -> Any:
    return cutoff.PaidBeforePosting(
      **{
        "side": "customer",
        "invoice_id": uid("inv-1"),
        "reference": "F-1",
        "entry_id": uid("je-cash"),
        "entry_date": "2027-01-14",
        "payment_row_id": uid("pay-1"),
        "payment_amount": 1250,
        "carry_entry_id": None,
        **over,
      }
    )

  async def preview(self, books: Books, items: list[Any], plans: list[Any]) -> Any:
    return await cutoff.preview_paid_before_posting_corrections(books.session, books.s.company_id, items, plans)

  async def test_takes_the_carry_from_the_plan_when_the_same_run_posts_it_and_shows_the_storno(self, books: Books) -> None:
    await books.entry(lines=E_CUSTOMER)
    plan = SimpleNamespace(side="customer", invoice_id=uid("inv-1"), reference="F-1", credit_note=False, mode="full", lines=C_CUSTOMER, total=1250)
    result = await self.preview(books, [self.item()], [plan])
    assert result.refusals == []
    [correction] = result.corrections
    assert shape(correction.corrected_lines) == [("1510", 0, 1250), ("1930", 1250, 0)]
    assert shape(correction.storno_lines) == [("1930", 0, 1250), ("2611", 250, 0), ("3001", 1000, 0)]

  async def test_takes_the_posted_carry_on_a_resume_and_lists_what_the_rule_cannot_do(self, books: Books) -> None:
    await books.entry(lines=E_CUSTOMER)
    await books.entry("je-carry", source_type="year_end", source_id=None, entry_date=date(2026, 12, 31), lines=C_CUSTOMER)
    await books.entry("je-odd", lines=[dr("1930", 1250), cr("3002", 1000), cr("2611", 250)])
    odd = self.item(invoice_id=uid("inv-2"), reference="F-2", entry_id=uid("je-odd"), carry_entry_id=uid("je-carry"))
    result = await self.preview(books, [self.item(carry_entry_id=uid("je-carry")), odd], [])
    assert [c.entry_id for c in result.corrections] == [uid("je-cash")]
    [refusal] = result.refusals
    assert (refusal.invoice_id, refusal.entry_id) == (uid("inv-2"), uid("je-odd"))
    assert "3002" in refusal.reason


@per_invoice_at_pin
class TestSkatteverketsShareUnderTheTwoSteps:
  """Kontantmetodens two steps for ROT/RUT (ML 2023:200 7 kap. 16 §; Skatteverket, "Så fungerar rotavdraget"): the
  customer's payment booked only the customer's share. Skatteverket's share not yet paid out on period end is a fordran
  on the day and is carried, on 1513 with its revenue and moms; one the payout already booked in the year is not."""

  async def seed(self, books: Books, *, cash_lines: list[dict[str, Any]] | None = None) -> None:
    await books.customer_invoice(
      "inv-rot",
      items=[{"unit_price": 10000, "line_total": 10000, "vat_amount": 2500, "deduction_type": "rot", "deduction_amount": 3750}],
      **ROT,
      invoice_number="F-ROT",
      invoice_date=date(2026, 9, 1),
      status="paid",
      paid_amount=8750,
      remaining_amount=0,
    )
    await books.customer_payment("ip-rot", invoice_id="inv-rot", amount=8750, payment_date=date(2026, 9, 20))
    await books.entry(source_id="inv-rot", entry_date=date(2026, 9, 20), lines=cash_lines)

  async def payout(self, books: Books, status: str, entry_date: date, decided: int | None = None) -> None:
    await books.put(
      "rot_rut_payout_requests",
      id="request",
      **books.owner,
      deduction_type="rot",
      name="Begäran",
      requested_total=3750,
      file_name="begaran.xml",
      status=status,
      decided_total=decided,
      settlement_journal_entry_id="je-payout",
    )
    await books.put("rot_rut_payout_request_items", request_id="request", invoice_id="inv-rot", requested_amount=3750, decided_amount=decided)
    await books.entry("je-payout", source_type="rot_rut_payout", source_id=None, entry_date=entry_date)

  async def test_carries_the_share_alone_when_the_payout_had_not_come(self, books: Books) -> None:
    # 1513 against 3 000 revenue and 750 moms.
    await self.seed(books)
    result = await books.collect()
    [doc] = result.carries
    plan = cutoff.build_kontantmetod_carry_plan(doc, "aktiebolag")
    assert (plan.side, plan.invoice_id, plan.mode, float(plan.total)) == ("customer", uid("inv-rot"), "full", 3750)
    assert plan.description == "Kundfaktura F-ROT: Skatteverkets andel ej utbetald vid bokslut (kontantmetoden)"
    lines = [(l["account_number"], float(l["debit_amount"]), float(l["credit_amount"])) for l in plan.lines]
    assert lines == [("1513", 3750, 0), ("3001", 0, 3000), ("2611", 0, 750)]
    assert result.rot_partial_manual == []

  async def test_carries_the_share_when_the_payout_came_after_period_end_even_if_already_booked(self, books: Books) -> None:
    await self.seed(books)
    await self.payout(books, "paid", date(2027, 1, 12))
    assert carried(await books.collect()) == {("customer", uid("inv-rot"))}

  async def test_carries_nothing_when_the_payout_in_the_year_booked_the_share(self, books: Books) -> None:
    await self.seed(books)
    await self.payout(books, "paid", date(2026, 10, 10))
    result = await books.collect()
    assert (result.carries, result.rot_partial_manual) == ([], [])

  async def test_carries_nothing_for_a_payment_booked_before_the_two_steps(self, books: Books) -> None:
    # Its 1513 holds the share.
    await self.seed(books, cash_lines=[dr("1513", 3750)])
    assert (await books.collect()).carries == []

  async def test_a_claim_approved_in_part_in_the_year_lists_the_refused_rest_for_a_manual_carry(self, books: Books) -> None:
    await self.seed(books)
    await self.payout(books, "partially_paid", date(2026, 10, 10), 3000)
    result = await books.collect()
    assert result.carries == []
    assert result.rot_partial_manual == ["F-ROT"]
    [target] = result.rot_partial_manual_invoices
    assert target == cutoff.RotPartialManualInvoice(
      invoice_id=uid("inv-rot"), reference="F-ROT", credit_note=False, open_customer_share_sek=750, open_deduction_sek=0, open_part_has_vat=True
    )
    plan = cutoff.build_kontantmetod_manual_carry_plan(target, [dr("1510", 750), cr("3001", 600), cr("2611", 150)])
    assert plan.total == 750
