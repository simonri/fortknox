"""src/lib/core/bookkeeping/__tests__/journal-entry-references.test.ts, against the database.

The TS fed each query a queued PostgREST result and asserted on the filters it sent; here the rows are real and the
filters are proven by the rows they keep out (a draft or cancelled invoice, another company's row, an id outside the
batch). Where the TS counted `.from()` calls, the cases count calls to the two seams the walk goes through
(get_invoice_references_for_journal_entries, one round trip pair per call, and fetch_chain_parents). Rows whose
links point at entries this case does not need are written with the FK triggers off (session_replication_role), as
the list-route tests do. Ids are uuids, so where the TS relied on fixture order the rows get ordered ids.

One TS sub-case has no counterpart: an invoice_payments row with a NULL invoice_id (invoice_id is NOT NULL in the
schema, so the defensive branch cannot be reached through a row).
"""

from collections.abc import Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import journal_entry_references as references
from api.bookkeeping.correction_chain import MAX_CHAIN_WALK
from api.bookkeeping.journal_entry_references import (
  INVOICE_SOURCED_ENTRY_TYPES,
  ExplainableJournalEntry,
  get_invoice_references_for_journal_entries,
  get_invoices_explaining_journal_entries,
  get_journal_entry_underlag_references,
)
from api.tests.fixtures.pg import Seeded, insert_document, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def ids(n: int) -> list[str]:
  """n fresh uuids in ascending order: rows the TS listed in fixture order get ids in that order."""
  return sorted(str(uuid4()) for _ in range(n))


async def replica(session: AsyncSession, sql: str, params: dict[str, Any]) -> None:
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(text(sql), params)
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def invoice(session: AsyncSession, s: Seeded, number: str, *, je: str | None = None, status: str = "sent", invoice_id: str | None = None) -> str:
  invoice_id = invoice_id or str(uuid4())
  await replica(
    session,
    """
      INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status, journal_entry_id)
      VALUES (:id, :u, :c, :n, DATE '2026-06-01', DATE '2026-07-01', :st, :je)
    """,
    {"id": invoice_id, "u": s.user_id, "c": s.company_id, "n": number, "st": status, "je": je},
  )
  return invoice_id


async def payment(session: AsyncSession, s: Seeded, invoice_id: str, je: str, *, payment_id: str | None = None) -> None:
  await replica(
    session,
    """
      INSERT INTO invoice_payments (id, user_id, company_id, invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:id, :u, :c, :i, DATE '2026-06-10', 100, :je)
    """,
    {"id": payment_id or str(uuid4()), "u": s.user_id, "c": s.company_id, "i": invoice_id, "je": je},
  )


async def supplier_invoice(
  session: AsyncSession, s: Seeded, number: str | None, *, document_id: UUID | None = None, registration: str | None = None, paid_by: str | None = None
) -> str:
  si = str(uuid4())
  await replica(
    session,
    """
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
                                     document_id, registration_journal_entry_id, payment_journal_entry_id)
      VALUES (:id, :u, :c, :sup, (SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c), :n,
              DATE '2026-06-01', DATE '2026-07-01', :doc, :reg, :pay)
    """,
    {"id": si, "u": s.user_id, "c": s.company_id, "sup": uuid4(), "n": number, "doc": document_id, "reg": registration, "pay": paid_by},
  )
  return si


async def supplier_payment(session: AsyncSession, s: Seeded, supplier_invoice_id: str, je: str) -> None:
  await replica(
    session,
    """
      INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, journal_entry_id)
      VALUES (:u, :c, :i, DATE '2026-06-10', 100, :je)
    """,
    {"u": s.user_id, "c": s.company_id, "i": supplier_invoice_id, "je": je},
  )


_number = iter(range(1, 10**6))


async def entry(
  session: AsyncSession,
  s: Seeded,
  *,
  entry_id: str | None = None,
  source_type: str = "manual",
  source_id: str | None = None,
  reverses_id: str | None = None,
  correction_of_id: str | None = None,
) -> str:
  entry_id = entry_id or str(uuid4())
  await replica(
    session,
    """
      INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description,
                                   source_type, source_id, status, reverses_id, correction_of_id)
      VALUES (:id, :u, :c, :fp, :n, 'A', DATE '2026-06-01', 'Test', :st, :sid, 'draft', :rev, :corr)
    """,
    {
      "id": entry_id,
      "u": s.user_id,
      "c": s.company_id,
      "fp": s.fiscal_period_id,
      "n": next(_number),
      "st": source_type,
      "sid": source_id,
      "rev": reverses_id,
      "corr": correction_of_id,
    },
  )
  return entry_id


async def salary_run(session: AsyncSession, s: Seeded, year: int, month: int) -> str:
  run_id = str(uuid4())
  await session.execute(
    text("""
      INSERT INTO salary_runs (id, company_id, user_id, period_year, period_month, payment_date)
      VALUES (:id, :c, :u, :y, :m, :d)
    """),
    {"id": run_id, "c": s.company_id, "u": s.user_id, "y": year, "m": month, "d": date(year, month, 25)},
  )
  return run_id


class TestGetJournalEntryUnderlagReferences:
  async def test_surfaces_a_customer_invoice_linked_only_via_a_cash_method_payment_row(self, session: AsyncSession) -> None:
    # The reported gap: debit 1930 / credit 3001, invoice linked through invoice_payments, no direct invoice link.
    s = await seed_company(session)
    je = str(uuid4())
    inv = await invoice(session, s, "003")
    await payment(session, s, inv, je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "invoice", "id": inv, "number": "003"}]

  async def test_surfaces_a_supplier_invoice_linked_via_its_registration_booking(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    si = await supplier_invoice(session, s, "LF-001", registration=je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "supplier_invoice", "id": si, "number": "LF-001"}]

  async def test_surfaces_the_retained_pdf_through_a_supplier_payment_reference(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    doc = await insert_document(session, s, None)
    await replica(session, "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id", {"je": str(uuid4()), "id": doc})
    si = await supplier_invoice(session, s, "LF-001", document_id=doc, paid_by=je)
    await supplier_payment(session, s, si, je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [
      {"type": "supplier_invoice", "id": si, "number": "LF-001", "document_id": str(doc)}
    ]

  async def test_withholds_a_floating_supplier_invoice_document_but_keeps_the_reference(self, session: AsyncSession) -> None:
    # An unanchored document sits outside the WORM deletion guards, so every missing-underlag surface refuses it.
    s = await seed_company(session)
    je = str(uuid4())
    doc = await insert_document(session, s, None)
    si = await supplier_invoice(session, s, "LF-001", document_id=doc, paid_by=je)
    await supplier_payment(session, s, si, je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "supplier_invoice", "id": si, "number": "LF-001"}]

  async def test_accepts_the_anchored_document_on_the_registration_link(self, session: AsyncSession) -> None:
    # The TS case fed the embedded document row in PostgREST's array form; the join has one form, so the scenario is
    # the same document claim reached through the registration link.
    s = await seed_company(session)
    je = str(uuid4())
    doc = await insert_document(session, s, None)
    await replica(session, "UPDATE document_attachments SET journal_entry_id = :je WHERE id = :id", {"je": str(uuid4()), "id": doc})
    si = await supplier_invoice(session, s, "LF-001", document_id=doc, registration=je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [
      {"type": "supplier_invoice", "id": si, "number": "LF-001", "document_id": str(doc)}
    ]

  async def test_names_a_supplier_invoice_without_the_suppliers_number_as_null(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    registered = await supplier_invoice(session, s, None, registration=je)
    paid = await supplier_invoice(session, s, None)
    await supplier_payment(session, s, paid, je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [
      {"type": "supplier_invoice", "id": registered, "number": None},
      {"type": "supplier_invoice", "id": paid, "number": None},
    ]

  async def test_returns_nothing_when_no_invoice_is_linked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await get_journal_entry_underlag_references(session, s.company_id, str(uuid4())) == []

  async def test_deduplicates_an_invoice_reachable_via_both_the_direct_link_and_a_payment_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    inv = await invoice(session, s, "003", je=je)
    await payment(session, s, inv, je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "invoice", "id": inv, "number": "003"}]

  async def test_returns_both_a_customer_and_a_supplier_invoice_customer_first(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je = str(uuid4())
    si = await supplier_invoice(session, s, "LF-2")
    await supplier_payment(session, s, si, je)
    inv = await invoice(session, s, "A1", je=je)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [
      {"type": "invoice", "id": inv, "number": "A1"},
      {"type": "supplier_invoice", "id": si, "number": "LF-2"},
    ]

  async def test_asks_only_for_issued_customer_invoices(self, session: AsyncSession) -> None:
    # #2298: a draft or cancelled invoice is no underlag, on the direct link and through a payment row alike (a draft
    # cannot hold the direct link: invoices_draft_has_no_verifikat).
    s = await seed_company(session)
    je = str(uuid4())
    cancelled = await invoice(session, s, "004", status="cancelled")
    await payment(session, s, cancelled, je)
    await payment(session, s, await invoice(session, s, "005", status="draft"), je)
    await invoice(session, s, "006", je=je, status="cancelled")
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == []

  async def test_surfaces_the_lonekorning_that_posted_the_entry_off_the_entry_own_source_columns(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    run = await salary_run(session, s, 2026, 7)
    je = await entry(session, s, source_type="salary_payment", source_id=run)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "salary_run", "id": run, "number": "2026-07"}]

  async def test_pads_the_salary_period_to_yyyy_mm(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    run = await salary_run(session, s, 2026, 3)
    je = await entry(session, s, source_type="salary_payment", source_id=run)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == [{"type": "salary_run", "id": run, "number": "2026-03"}]

  async def test_never_returns_a_dead_link(self, session: AsyncSession) -> None:
    # A source_id with no readable run (deleted, or another company's) yields nothing.
    s = await seed_company(session)
    je = await entry(session, s, source_type="salary_payment", source_id=str(uuid4()))
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == []

  async def test_leaves_a_non_salary_source_type_alone(self, session: AsyncSession) -> None:
    # A run whose id the entry happens to carry under another source type is not read.
    s = await seed_company(session)
    run = await salary_run(session, s, 2026, 7)
    je = await entry(session, s, source_type="bank_transaction", source_id=run)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == []

  async def test_scopes_both_salary_reads_to_the_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    foreign_run = await salary_run(session, other, 2026, 7)
    je = await entry(session, s, source_type="salary_payment", source_id=foreign_run)
    assert await get_journal_entry_underlag_references(session, s.company_id, je) == []
    own_run = await salary_run(session, s, 2026, 8)
    foreign_entry = await entry(session, other, source_type="salary_payment", source_id=own_run)
    assert await get_journal_entry_underlag_references(session, s.company_id, foreign_entry) == []


class TestGetInvoiceReferencesForJournalEntries:
  async def test_returns_nothing_without_a_round_trip_for_an_empty_id_list(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    real = session.execute

    async def execute(*args: Any, **kwargs: Any) -> Any:
      calls.append(args)
      return await real(*args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    assert await get_invoice_references_for_journal_entries(session, uuid4(), []) == {}
    assert calls == []

  async def test_maps_the_registration_link_and_payment_rows_onto_their_entries_deduplicated(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    je1, je2, je3 = (str(uuid4()) for _ in range(3))
    pay_a, pay_b, pay_c = ids(3)
    reg = await invoice(session, s, "1", je=je1)
    imported = await invoice(session, s, "2")
    other = await invoice(session, s, "3")
    # The reported case: a SIE-imported voucher matched to an invoice.
    await payment(session, s, imported, je2, payment_id=pay_a)
    # Same invoice already reached through the direct link: once.
    await payment(session, s, reg, je1, payment_id=pay_b)
    # One deposit settling two invoices: both are references.
    await payment(session, s, other, je2, payment_id=pay_c)
    refs = await get_invoice_references_for_journal_entries(session, s.company_id, [je1, je2, je3])
    assert list(refs.items()) == [(je1, [reg]), (je2, [imported, other])]

  async def test_scopes_both_lookups_to_the_company_and_the_given_ids(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    je1, je2, outside = (str(uuid4()) for _ in range(3))
    await invoice(session, other, "X1", je=je1)
    await payment(session, other, await invoice(session, other, "X2"), je2)
    await invoice(session, s, "O1", je=outside)
    await payment(session, s, await invoice(session, s, "O2"), outside)
    assert await get_invoice_references_for_journal_entries(session, s.company_id, [je1, je2]) == {}

  async def test_asks_only_for_issued_invoices_on_both_links(self, session: AsyncSession) -> None:
    # Mirrors the RPC status guard: the payment row of a non-issued invoice never comes back.
    s = await seed_company(session)
    je = str(uuid4())
    await invoice(session, s, "C2", je=je, status="cancelled")
    for number, status in (("D1", "draft"), ("C1", "cancelled")):
      await payment(session, s, await invoice(session, s, number, status=status), je)
    assert await get_invoice_references_for_journal_entries(session, s.company_id, [je]) == {}


class Spy:
  def __init__(self, real: Callable[..., Any]) -> None:
    self.real = real
    self.calls: list[list[str]] = []

  async def __call__(self, session: AsyncSession, company_id: Any, entry_ids: Any) -> Any:
    self.calls.append(list(entry_ids))
    return await self.real(session, company_id, entry_ids)


class Walk:
  """The explainer with its two seams spied: `lookups` (one invoice-side round trip pair each, the TS's two `.from()`
  calls) and `fetches` (the parent reads, the TS's journal_entries `.in('id', ...)` calls)."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, session: AsyncSession, s: Seeded) -> None:
    self.session, self.s = session, s
    self.lookups = Spy(references.get_invoice_references_for_journal_entries)
    self.fetches = Spy(references.fetch_chain_parents)
    monkeypatch.setattr(references, "get_invoice_references_for_journal_entries", self.lookups)
    monkeypatch.setattr(references, "fetch_chain_parents", self.fetches)

  async def run(self, entries: list[ExplainableJournalEntry]) -> dict[str, list[str]]:
    return await get_invoices_explaining_journal_entries(self.session, self.s.company_id, entries)


def engine(entry_id: str, source_id: str) -> ExplainableJournalEntry:
  return {"id": entry_id, "source_type": "invoice_created", "source_id": source_id}


def storno(entry_id: str, reverses_id: str, source_id: str | None = None) -> ExplainableJournalEntry:
  return {"id": entry_id, "source_type": "storno", "source_id": source_id, "reverses_id": reverses_id}


def correction(entry_id: str, correction_of_id: str) -> ExplainableJournalEntry:
  return {"id": entry_id, "source_type": "correction", "source_id": None, "correction_of_id": correction_of_id}


def other(entry_id: str, source_type: str = "import", source_id: str | None = None) -> ExplainableJournalEntry:
  return {"id": entry_id, "source_type": source_type, "source_id": source_id}


@pytest_asyncio.fixture
async def walk(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Walk:
  return Walk(monkeypatch, session, await seed_company(session))


class TestGetInvoicesExplainingJournalEntries:
  async def test_pins_the_engine_source_types_whose_source_id_is_a_register_invoice(self) -> None:
    # rot_rut_payout carries the ROT/RUT request id, never an invoice.
    assert sorted(INVOICE_SOURCED_ENTRY_TYPES) == ["credit_note", "invoice_cash_payment", "invoice_created", "invoice_paid", "reminder_fee"]

  async def test_returns_nothing_without_a_round_trip_for_an_empty_list(self, walk: Walk) -> None:
    assert await walk.run([]) == {}
    assert (walk.lookups.calls, walk.fetches.calls) == ([], [])

  async def test_attributes_an_engine_entry_by_its_source_id_with_no_round_trip_even_when_that_invoice_is_gone(self, walk: Walk) -> None:
    # A missing invoice is a data defect for the caller to report, never a reason to fall silent.
    je, gone = str(uuid4()), str(uuid4())
    assert list((await walk.run([engine(je, gone)])).items()) == [(je, [gone])]
    assert (walk.lookups.calls, walk.fetches.calls) == ([], [])

  async def test_resolves_a_non_engine_entry_through_the_invoice_side_links(self, walk: Walk) -> None:
    je = str(uuid4())
    inv = await invoice(walk.session, walk.s, "X")
    await payment(walk.session, walk.s, inv, je)
    assert list((await walk.run([other(je)])).items()) == [(je, [inv])]
    assert len(walk.lookups.calls) == 1

  async def test_a_storno_in_the_same_batch_as_its_engine_original_inherits_the_invoice_without_a_fetch(self, walk: Walk) -> None:
    # #2351
    original, reversal, inv = (str(uuid4()) for _ in range(3))
    refs = await walk.run([engine(original, inv), storno(reversal, original)])
    assert refs[original] == [inv]
    assert refs[reversal] == [inv]
    assert walk.fetches.calls == []
    assert len(walk.lookups.calls) == 1

  async def test_follows_reverses_id_never_the_copied_source_id(self, walk: Walk) -> None:
    # reverse_entry copies the original's source_id verbatim; on a bank booking that is a transaction id, which no
    # reader may take for an invoice. A storno of a bank booking resolves to nothing.
    booking, reversal, tx = (str(uuid4()) for _ in range(3))
    refs = await walk.run([other(booking, "bank_transaction", tx), storno(reversal, booking, tx)])
    assert refs == {}
    assert walk.fetches.calls == []

  async def test_fetches_an_original_outside_the_batch_by_id_company_scoped_and_both_its_storno_and_its_correction_inherit(self, walk: Walk) -> None:
    # The storno of a May invoice booked in June: June only holds the storno and the correction, so the original is
    # loaded by id, once.
    inv = str(uuid4())
    original = await entry(walk.session, walk.s, source_type="invoice_created", source_id=inv)
    reversal, corrected = str(uuid4()), str(uuid4())
    refs = await walk.run([storno(reversal, original), correction(corrected, original)])
    assert refs[reversal] == [inv]
    assert refs[corrected] == [inv]
    assert walk.fetches.calls == [[original]]
    # Company scoped: another company's original is not read.
    elsewhere = await seed_company(walk.session)
    foreign = await entry(walk.session, elsewhere, source_type="invoice_created", source_id=inv)
    assert await walk.run([storno(str(uuid4()), foreign)]) == {}

  async def test_a_storno_of_a_linked_import_inherits_every_invoice_the_payment_rows_name(self, walk: Walk) -> None:
    # The link lives on the original; the storno gets the whole list, so a mixed-customer settlement stays mixed.
    imported, reversal = str(uuid4()), str(uuid4())
    pay_1, pay_2 = ids(2)
    inv_a = await invoice(walk.session, walk.s, "A")
    inv_b = await invoice(walk.session, walk.s, "B")
    await payment(walk.session, walk.s, inv_a, imported, payment_id=pay_1)
    await payment(walk.session, walk.s, inv_b, imported, payment_id=pay_2)
    refs = await walk.run([other(imported), storno(reversal, imported)])
    assert refs[reversal] == [inv_a, inv_b]
    assert walk.fetches.calls == []

  async def test_an_explicit_link_on_the_correction_itself_wins_over_the_inherited_one(self, walk: Walk) -> None:
    corrected, original = str(uuid4()), str(uuid4())
    new_invoice = await invoice(walk.session, walk.s, "N", je=corrected)
    assert list((await walk.run([correction(corrected, original)])).items()) == [(corrected, [new_invoice])]
    assert walk.fetches.calls == []

  async def test_walks_a_chain_of_corrections_up_to_its_root_one_fetch_per_generation(self, walk: Walk) -> None:
    inv = str(uuid4())
    root = await entry(walk.session, walk.s, source_type="invoice_created", source_id=inv)
    first = await entry(walk.session, walk.s, source_type="correction", correction_of_id=root)
    second = str(uuid4())
    refs = await walk.run([correction(second, first)])
    assert refs[second] == [inv]
    assert walk.fetches.calls == [[first], [root]]

  async def test_mirror_a_storno_whose_original_no_invoice_explains_resolves_to_nothing_without_a_fetch(self, walk: Walk) -> None:
    manual, reversal = str(uuid4()), str(uuid4())
    assert await walk.run([other(manual, "manual"), storno(reversal, manual)]) == {}
    assert walk.fetches.calls == []
    assert len(walk.lookups.calls) == 1

  async def test_a_cycle_terminates_without_a_fetch(self, walk: Walk) -> None:
    a, b = str(uuid4()), str(uuid4())
    assert await walk.run([storno(a, b), storno(b, a)]) == {}
    assert walk.fetches.calls == []

  async def test_bounds_an_in_batch_chain_at_max_chain_walk_links_in_either_batch_order(self, walk: Walk) -> None:
    # PR #2354 review: je-0 is the engine root and je-k the storno of je-(k-1), eleven links in one batch. The ten
    # within the cap inherit, the eleventh does not, the same answer the fetched walk gives. Both orders.
    inv = str(uuid4())
    chain_ids = [str(uuid4()) for _ in range(MAX_CHAIN_WALK + 2)]
    chain = [engine(chain_ids[0], inv)] + [storno(chain_ids[k], chain_ids[k - 1]) for k in range(1, MAX_CHAIN_WALK + 2)]
    for batch in (chain, list(reversed(chain))):
      walk.fetches.calls.clear()
      refs = await walk.run(batch)
      for k in range(MAX_CHAIN_WALK + 1):
        assert refs[chain_ids[k]] == [inv], f"je-{k}"
      assert chain_ids[MAX_CHAIN_WALK + 1] not in refs
      assert walk.fetches.calls == []

  async def test_stops_a_chain_that_never_reaches_a_root_at_max_chain_walk_generations(self, walk: Walk) -> None:
    # p(k+1) is the storno of p(k+2), all the way up: the walk never finds a root.
    chain_ids = [str(uuid4()) for _ in range(MAX_CHAIN_WALK + 3)]
    for k in range(1, MAX_CHAIN_WALK + 2):
      await entry(walk.session, walk.s, entry_id=chain_ids[k], source_type="storno", reverses_id=chain_ids[k + 1])
    refs = await walk.run([storno(str(uuid4()), chain_ids[1])])
    assert refs == {}
    assert len(walk.fetches.calls) == MAX_CHAIN_WALK
