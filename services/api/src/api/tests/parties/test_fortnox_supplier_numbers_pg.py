"""Ports of the pg suites for the Fortnox löpnummer (GivenNumber) and the supplier's own invoice number (crm#1157):

- tests/pg/fortnox-reused-supplier-number.pg.test.ts (1 case), which ran tests/pg/sql/fortnox-reused-supplier-number.sql:
  a supplier that reuses its number (crm#1039) costs no invoice in commit_provider_migration_records
- tests/pg/fortnox-supplier-number-repair.pg.test.ts (7 cases; 6 ported, 1 dropped): the repair of the numbers the
  import stored as löpnummer, and its revert

Both subjects are PortStubs, import_export's provider-migration RPCs and purchasing's repair and revert RPCs, so both
suites are needs_stub. The scripts ran as service_role: the user-less server path here. Dropped: "is callable by
service_role only" and the same half of "needs a company, a correlation id ...", which asserted EXECUTE grants (PLAN 4.1
step 4: no database roles). A refusal is an exception carrying the RPC's sqlstate.
"""

from collections.abc import Awaitable
from datetime import date
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.migration_providers.service import (
  claim_provider_migration_job,
  commit_provider_migration_records,
  create_provider_migration_job,
  save_provider_migration_page,
)
from api.supplier_invoices.service import repair_fortnox_supplier_invoice_numbers, revert_fortnox_supplier_invoice_numbers
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ACTOR = {"type": "user", "id": str(uuid4()), "label": "pg-real"}
HEADER = {"invoice_date": "2026-06-01", "total": 1250, "currency": "SEK", "is_credit_note": False}
arrival_numbers = count(1)

Numbers = tuple[str | None, str | None]
Referenced = tuple[str | None, str | None, str | None]


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await session.execute(text(sql), params)


async def insert_supplier(session: AsyncSession, c: Seeded) -> UUID:
  return await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Leverantör AB') RETURNING id", u=c.user_id, c=c.company_id)


async def insert_invoice(
  session: AsyncSession,
  c: Seeded,
  supplier_id: UUID,
  number: str | None,
  *,
  fortnox: str | None = None,
  total: int = 1250,
  day: date = date(2026, 6, 1),
  status: str = "registered",
  reference: str | None = None,
) -> UUID:
  return await scalar(
    session,
    """INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, fortnox_number, invoice_date, due_date,
                                      status, currency, subtotal, vat_amount, total, remaining_amount, is_credit_note, payment_reference)
       VALUES (:u, :c, :s, :arrival, :number, :fortnox, :day, '2026-06-30', :status, 'SEK', :total, 0, :total, :total, false, :reference) RETURNING id""",
    u=c.user_id,
    c=c.company_id,
    s=supplier_id,
    arrival=next(arrival_numbers),
    number=number,
    fortnox=fortnox,
    day=day,
    status=status,
    total=total,
    reference=reference,
  )


async def referenced(session: AsyncSession, invoice_id: UUID) -> Referenced:
  """(supplier_invoice_number, payment_reference, fortnox_number)"""
  number, reference, fortnox = (
    await session.execute(text("SELECT supplier_invoice_number, payment_reference, fortnox_number FROM supplier_invoices WHERE id = :id"), {"id": invoice_id})
  ).one()
  return number, reference, fortnox


async def numbers(session: AsyncSession, invoice_id: UUID) -> Numbers:
  """(supplier_invoice_number, fortnox_number)"""
  number, _, fortnox = await referenced(session, invoice_id)
  return number, fortnox


async def events(session: AsyncSession, company_id: UUID, event_type: str = "SupplierInvoiceNumberCorrected") -> dict[UUID, dict[str, Any]]:
  """The company's events by the invoice they are about, at most one each."""
  rows = (
    await session.execute(
      text("""
        SELECT event_id, aggregate_id, correlation_id, causation_id, payload, actor FROM processing_history
        WHERE company_id = :c AND event_type = :type ORDER BY seq
      """),
      {"c": company_id, "type": event_type},
    )
  ).mappings()
  found = [dict(row) for row in rows]
  by_invoice = {UUID(str(row["aggregate_id"])): row for row in found}
  assert len(by_invoice) == len(found)
  return by_invoice


async def repair(
  session: AsyncSession,
  company_id: UUID | None,
  records: list[dict[str, Any]],
  *,
  dry_run: bool = True,
  actor: dict[str, Any] | None = ACTOR,
  correlation_id: UUID | None = None,
) -> dict[str, Any]:
  rows = [{**HEADER, "source": "stored_payload", **record} for record in records]
  return await repair_fortnox_supplier_invoice_numbers(session, company_id, rows, actor, dry_run, correlation_id)


async def revert(
  session: AsyncSession, company_id: UUID | None, correlation_id: UUID | None, *, dry_run: bool = True, actor: dict[str, Any] | None = ACTOR
) -> dict[str, Any]:
  return await revert_fortnox_supplier_invoice_numbers(session, company_id, correlation_id, actor, dry_run)


def record(given: str, number: str | None, **header: Any) -> dict[str, Any]:
  return {"given_number": given, "invoice_number": number, **header}


def outcome(report: dict[str, Any], given: str | None, *keys: str) -> tuple[Any, ...]:
  """The outcome of a Fortnox record in the report, with the further `keys` of its row."""
  row = next(row for row in report["rows"] if row["given_number"] == given)
  return (row["outcome"], *(row[key] for key in keys))


async def sqlstate(session: AsyncSession, call: Awaitable[Any]) -> str | None:
  with pytest.raises(Exception) as raised:
    async with session.begin_nested():
      await call
  return getattr(raised.value, "sqlstate", None)


def picked(payload: dict[str, Any], *keys: str) -> dict[str, Any]:
  return {key: payload[key] for key in keys}


@pytest.mark.needs_stub("api.migration_providers.service.commit_provider_migration_records")
class TestReusedSupplierNumber:
  async def test_keeps_every_fortnox_invoice_of_a_supplier_that_reuses_its_invoice_number(self, session: AsyncSession) -> None:
    u = await insert_user(session)
    company = await insert_company(session, u, name="Fortnox reused number test")
    await insert_company_member(session, company, u)
    consent, worker = uuid4(), uuid4()
    await run(
      session,
      """INSERT INTO provider_consents (id, company_id, name, provider, org_number, status)
         VALUES (:id, :c, 'Fortnox reused number test', 'fortnox', '556000-0004', 1)""",
      id=consent,
      c=company,
    )
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'fortnox', 'not-a-real-token')", id=consent)
    await run(
      session,
      """INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status)
         VALUES (:c, :u, 'test.se', md5(CAST(:hash AS text)), 4, 'completed')""",
      c=company,
      u=u,
      hash=str(company),
    )

    # The shape entity-mapper.ts mapSupplierInvoice hands the worker, with the contract number an insurer prints on
    # every invoice.
    base = {
      "supplier_invoice_number": "AVT-1001",
      "invoice_date": "2026-08-01",
      "due_date": "2026-08-31",
      "currency": "SEK",
      "subtotal": 800,
      "subtotal_sek": 800,
      "vat_amount": 200,
      "vat_amount_sek": 200,
      "total": 1000,
      "total_sek": 1000,
      "vat_treatment": "standard_25",
      "status": "registered",
      "remaining_amount": 1000,
      "is_credit_note": False,
      "payment_reference": None,
    }
    september = {**base, "invoice_date": "2026-09-01", "due_date": "2026-09-30"}
    party = {"name": "Försäkring AB", "org_number": "5566778822"}

    await create_provider_migration_job(session, company, u, consent, ["suppliers", "supplierInvoices"], None)
    job_id = await scalar(session, "SELECT id FROM migration_jobs WHERE company_id = :c", c=company)
    job = await claim_provider_migration_job(session, worker, job_id)
    attempt = job["attempt"]

    async def save(resource: str, *source_ids: str) -> None:
      page = [{"source_id": source_id, "payload": "c", "payload_hash": "h"} for source_id in source_ids]
      await save_provider_migration_page(session, job_id, worker, attempt, resource, 1, page, None)

    await save("suppliers", "sup-1")
    await save("supplierInvoices", "101", "102", "103", "104", "105")

    async def chunk(source_id: str) -> Any:
      return (
        await session.execute(
          text("SELECT id, state, target_id, error_code, receipt FROM migration_job_chunks WHERE job_id = :j AND source_id = :s"),
          {"j": job_id, "s": source_id},
        )
      ).one()

    async def commit(*rows: tuple[str, dict[str, Any]]) -> None:
      records = [{"id": str((await chunk(source_id)).id), "party_source_id": "sup-1", "party": party, "row": row, "items": []} for source_id, row in rows]
      await commit_provider_migration_records(session, job_id, worker, attempt, records)

    await commit_provider_migration_records(session, job_id, worker, attempt, [{"id": str((await chunk("sup-1")).id), "row": party}])
    assert (await chunk("sup-1")).target_id is not None, "fixture: supplier was not imported"

    # 1. Two Fortnox invoices with the supplier's same number on two dates are two rows, each with its own löpnummer.
    # The second keeps the number as its payment reference: only one live invoice per supplier holds a number.
    await commit(("101", base), ("102", september))
    first, second = await chunk("101"), await chunk("102")
    assert first.state == "imported"
    assert (second.state, second.receipt["warnings"]["numberAsPaymentReference"]) == ("imported", True)
    assert first.target_id != second.target_id, "two Fortnox invoices became one row"
    assert await numbers(session, first.target_id) == ("AVT-1001", "101")
    assert await referenced(session, second.target_id) == (None, "AVT-1001", "102")

    # 2. Both again, with their source maps gone: each is found by its löpnummer, nothing is stored twice and nothing
    # reads as ambiguous.
    await run(
      session, "DELETE FROM migration_source_records WHERE company_id = :c AND resource = 'supplierInvoices' AND source_id IN ('101', '102')", c=company
    )
    await run(
      session,
      "UPDATE migration_job_chunks SET state = 'pending', target_id = NULL, receipt = '{}' WHERE id = ANY(:ids)",
      ids=[first.id, second.id],
    )
    await commit(("102", september), ("101", base))
    for source_id, before in (("101", first), ("102", second)):
      again = await chunk(source_id)
      assert (again.state, again.target_id, again.receipt["imported"]) == ("imported", before.target_id, False), "not found again by its löpnummer"

    # 3. The same number on the same date as an invoice holding it, for another amount: refused, as for every provider.
    larger = {"total": 1100, "total_sek": 1100, "subtotal": 880, "subtotal_sek": 880, "vat_amount": 220, "vat_amount_sek": 220, "remaining_amount": 1100}
    await commit(("103", {**base, **larger}))
    refused = await chunk("103")
    assert (refused.state, refused.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN")

    # 3b. Another löpnummer on the very same number, date and amount (the invoice registered twice in Fortnox):
    # refused, never folded into the row of the other löpnummer.
    await commit(("105", base))
    twin = await chunk("105")
    assert (twin.state, twin.error_code) == ("needs_attention", "MIGRATION_INVOICE_AMBIGUOUS")
    assert (await numbers(session, first.target_id))[1] == "101", "the first row lost its löpnummer"

    # 4. The same number on another date, on a record with its own payment reference: both cannot be kept, refused as
    # for every provider.
    await commit(("104", {**base, "invoice_date": "2026-10-01", "due_date": "2026-10-31", "payment_reference": "4455667788"}))
    own_reference = await chunk("104")
    assert (own_reference.state, own_reference.error_code) == ("needs_attention", "MIGRATION_INVOICE_NUMBER_TAKEN")

    assert await scalar(session, "SELECT count(*) FROM supplier_invoices WHERE company_id = :c", c=company) == 2, "invoices were duplicated or dropped"


@pytest.mark.needs_stub("api.supplier_invoices.service.repair_fortnox_supplier_invoice_numbers")
class TestRepairFortnoxSupplierInvoiceNumbers:
  async def test_reports_every_case_in_a_dry_run_corrects_only_a_number_that_still_is_the_lopnummer_and_logs_who_and_when(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    s1, s2 = await insert_supplier(session, c), await insert_supplier(session, c)

    by_column = await insert_invoice(session, c, s1, "101", fortnox="101")
    legacy = await insert_invoice(session, c, s1, "102")
    same_number = await insert_invoice(session, c, s1, "103")
    no_number = await insert_invoice(session, c, s1, "104")
    edited = await insert_invoice(session, c, s1, "EGET-1", fortnox="105")
    taken = await insert_invoice(session, c, s1, "106", fortnox="106")
    hand_entered = await insert_invoice(session, c, s1, "INV-106")
    drifted = await insert_invoice(session, c, s1, "107", fortnox="107", total=999)
    legacy_drifted = await insert_invoice(session, c, s1, "117", day=date(2026, 5, 1))
    twin_a = await insert_invoice(session, c, s1, "108")
    twin_b = await insert_invoice(session, c, s2, "108")
    credited_taken = await insert_invoice(session, c, s1, "109", fortnox="109", status="credited")
    await insert_invoice(session, c, s1, "INV-109")

    # A payment file made from Fortknox with the löpnummer as reference.
    batch_id = await scalar(
      session,
      """INSERT INTO supplier_payment_batches (company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
         VALUES (:c, :u, 'bg_lb', 1250, 1, 'MSG-1', '{}') RETURNING id""",
      c=c.company_id,
      u=c.user_id,
    )
    await run(
      session,
      """INSERT INTO supplier_payment_batch_items
           (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name, reference_type, reference)
         VALUES (:b, :c, :i, 1250, '2026-06-20', 'bankgiro', '123-4567', 'Leverantör AB', 'invoice_number', '101')""",
      b=batch_id,
      c=c.company_id,
      i=by_column,
    )

    # Another company's invoice with the same löpnummer is never reached.
    other = await seed_company(session)
    other_invoice = await insert_invoice(session, other, await insert_supplier(session, other), "101", fortnox="101")

    records = [
      record("101", "INV-101"),
      record("102", "INV-102"),
      record("103", "103"),
      record("104", "   "),
      record("105", "INV-105"),
      record("106", "INV-106"),
      record("107", "INV-107"),
      record("117", "INV-117"),
      record("108", "INV-108"),
      record("109", "INV-109"),
      record("999", "INV-999"),
      record("", "INV-0"),
    ]

    dry = await repair(session, c.company_id, records, actor=None)
    assert dry["dry_run"] is True
    assert dry["correlation_id"] is None
    assert dry["counts"] == {
      "corrected": 3,
      "already_correct": 1,
      "no_supplier_number": 1,
      "changed_by_user": 1,
      "number_taken": 1,
      "header_mismatch": 2,
      "ambiguous": 1,
      "not_found": 1,
      "invalid_row": 1,
    }
    assert outcome(dry, "101", "invoice_id", "old_number", "new_number", "stamped") == ("corrected", str(by_column), "101", "INV-101", False)
    assert outcome(dry, "101", "old_reference_used")[1] == [{"source": "payment_file", "status": "created", "date": "2026-06-20"}]
    assert outcome(dry, "102", "invoice_id", "stamped") == ("corrected", str(legacy), True)
    assert outcome(dry, "103", "invoice_id", "stamped") == ("already_correct", str(same_number), True)
    assert outcome(dry, "104", "invoice_id", "stamped") == ("no_supplier_number", str(no_number), True)
    assert outcome(dry, "105", "invoice_id") == ("changed_by_user", str(edited))
    assert outcome(dry, "106", "invoice_id") == ("number_taken", str(taken))
    assert outcome(dry, "107", "invoice_id") == ("header_mismatch", str(drifted))
    assert outcome(dry, "117", "invoice_id") == ("header_mismatch", None)
    assert outcome(dry, "108", "invoice_id") == ("ambiguous", None)
    # A credited invoice is outside the unique rule: its number can follow the supplier's even where a live invoice
    # already has it.
    assert outcome(dry, "109", "invoice_id") == ("corrected", str(credited_taken))
    assert outcome(dry, "999", "invoice_id") == ("not_found", None)
    assert outcome(dry, None) == ("invalid_row",)

    # The dry run wrote nothing.
    assert await numbers(session, by_column) == ("101", "101")
    assert await numbers(session, legacy) == ("102", None)
    assert await numbers(session, same_number) == ("103", None)
    assert await events(session, c.company_id) == {}

    correlation_id = uuid4()
    written = await repair(session, c.company_id, records, dry_run=False, correlation_id=correlation_id)
    assert written["correlation_id"] == str(correlation_id)
    assert written["counts"] == dry["counts"]

    assert await numbers(session, by_column) == ("INV-101", "101")
    assert await numbers(session, legacy) == ("INV-102", "102")
    assert await numbers(session, same_number) == ("103", "103")
    assert await numbers(session, no_number) == ("104", "104")
    assert await numbers(session, credited_taken) == ("INV-109", "109")
    # Every case that is not a correction stays exactly as it was.
    assert await numbers(session, edited) == ("EGET-1", "105")
    assert await numbers(session, taken) == ("106", "106")
    assert await numbers(session, hand_entered) == ("INV-106", None)
    assert await numbers(session, drifted) == ("107", "107")
    assert await numbers(session, legacy_drifted) == ("117", None)
    assert await numbers(session, twin_a) == ("108", None)
    assert await numbers(session, twin_b) == ("108", None)
    assert await numbers(session, other_invoice) == ("101", "101")

    # One event per correction, none for a stamp, with who, when and both numbers.
    logged = await events(session, c.company_id)
    assert set(logged) == {by_column, legacy, credited_taken}
    for event in logged.values():
      assert event["correlation_id"] == correlation_id
      assert picked(event["actor"], "type", "id") == picked(ACTOR, "type", "id")
    assert picked(logged[legacy]["payload"], "issue", "fortnox_number", "source") == {
      "issue": "crm#1157",
      "fortnox_number": "102",
      "source": "stored_payload",
    }
    assert picked(logged[legacy]["payload"]["before"], "supplier_invoice_number", "fortnox_number") == {
      "supplier_invoice_number": "102",
      "fortnox_number": None,
    }
    assert picked(logged[legacy]["payload"]["after"], "supplier_invoice_number", "fortnox_number") == {
      "supplier_invoice_number": "INV-102",
      "fortnox_number": "102",
    }

    # A rerun changes nothing and logs nothing new.
    rerun = await repair(session, c.company_id, records, dry_run=False)
    assert "corrected" not in rerun["counts"]
    assert outcome(rerun, "101", "stamped") == ("already_correct", False)
    assert outcome(rerun, "102", "stamped") == ("already_correct", False)
    assert len(await events(session, c.company_id)) == 3

  async def test_applies_crm_1039_a_number_another_invoice_of_the_supplier_keeps_becomes_the_payment_reference_earliest_invoice_first(
    self, session: AsyncSession
  ) -> None:
    c = await seed_company(session)
    s_a, s_b, s_c, s_d, s_e, s_f = [await insert_supplier(session, c) for _ in range(6)]
    may_first = date(2026, 5, 1)

    # An invoice entered by hand keeps AG-1 since May: the June one gets it as reference.
    await insert_invoice(session, c, s_a, "AG-1", day=may_first)
    reused = await insert_invoice(session, c, s_a, "301")
    # Two imports with the same reference: the earlier invoice keeps the number although its löpnummer is the higher.
    april = await insert_invoice(session, c, s_b, "402", day=date(2026, 4, 1))
    may = await insert_invoice(session, c, s_b, "401", day=may_first)
    # Another payment reference (an OCR) on the invoice: both cannot be kept.
    await insert_invoice(session, c, s_c, "Y-1", day=may_first)
    with_ocr = await insert_invoice(session, c, s_c, "601", reference="7001234")
    # A number-less invoice keeps Z-1 as reference on the same date: the same invoice.
    await insert_invoice(session, c, s_d, "Z-1", day=date(2026, 3, 1))
    await insert_invoice(session, c, s_d, None, reference="Z-1")
    same_day = await insert_invoice(session, c, s_d, "701")
    # The supplier's number of one is the löpnummer of another invoice this run moves: it waits for that one and then
    # takes the number.
    mover = await insert_invoice(session, c, s_e, "801", fortnox="801")
    waiter = await insert_invoice(session, c, s_e, "802", fortnox="802", day=may_first)
    # Two invoices each holding the other's number: left alone.
    swap_a = await insert_invoice(session, c, s_f, "901", fortnox="901")
    swap_b = await insert_invoice(session, c, s_f, "902", fortnox="902")

    records = [
      record("301", "AG-1"),
      record("401", "MONTHLY", invoice_date="2026-05-01"),
      record("402", "MONTHLY", invoice_date="2026-04-01"),
      record("601", "Y-1"),
      record("701", "Z-1"),
      record("801", "E-REAL"),
      record("802", "801", invoice_date="2026-05-01"),
      record("901", "902"),
      record("902", "901"),
    ]

    dry = await repair(session, c.company_id, records, actor=None)
    assert dry["counts"] == {"corrected": 3, "reused_number": 2, "number_taken": 4}
    assert outcome(dry, "301", "payment_reference") == ("reused_number", "AG-1")
    assert outcome(dry, "402", "new_number") == ("corrected", "MONTHLY")
    assert outcome(dry, "401", "payment_reference") == ("reused_number", "MONTHLY")
    assert outcome(dry, "801") == ("corrected",)
    assert outcome(dry, "802", "new_number") == ("corrected", "801")
    for given in ("601", "701", "901", "902"):
      assert outcome(dry, given) == ("number_taken",)
    assert await referenced(session, reused) == ("301", None, None)

    written = await repair(session, c.company_id, records, dry_run=False)
    assert written["counts"] == dry["counts"]

    assert await referenced(session, reused) == (None, "AG-1", "301")
    assert await referenced(session, april) == ("MONTHLY", None, "402")
    assert await referenced(session, may) == (None, "MONTHLY", "401")
    assert await referenced(session, with_ocr) == ("601", "7001234", None)
    assert await referenced(session, same_day) == ("701", None, None)
    assert await numbers(session, mover) == ("E-REAL", "801")
    assert await numbers(session, waiter) == ("801", "802")
    assert await numbers(session, swap_a) == ("901", "901")
    assert await numbers(session, swap_b) == ("902", "902")

    logged = await events(session, c.company_id)
    assert len(logged) == 5
    payload = logged[reused]["payload"]
    assert picked(payload, "rule", "fortnox_number") == {"rule": "reused_number_as_payment_reference", "fortnox_number": "301"}
    columns = ("supplier_invoice_number", "payment_reference", "fortnox_number")
    assert tuple(payload["before"][k] for k in columns) == ("301", None, None)
    assert tuple(payload["after"][k] for k in columns) == (None, "AG-1", "301")

    # A rerun leaves everything as it is.
    rerun = await repair(session, c.company_id, records, dry_run=False)
    assert not {"corrected", "reused_number"} & set(rerun["counts"])
    assert len(await events(session, c.company_id)) == 5

  async def test_records_its_write_order_and_a_revert_restores_number_and_payment_reference_exactly_in_reverse_order(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    s_a, s_e, s_p, s_q, s_x = [await insert_supplier(session, c) for _ in range(5)]
    may_first = date(2026, 5, 1)
    await insert_invoice(session, c, s_a, "AG-1", day=may_first)
    reused = await insert_invoice(session, c, s_a, "301")
    mover = await insert_invoice(session, c, s_e, "801", fortnox="801")
    waiter = await insert_invoice(session, c, s_e, "802", fortnox="802", day=may_first)
    with_ocr = await insert_invoice(session, c, s_p, "101", reference="7001234")
    retaken = await insert_invoice(session, c, s_q, "121")
    edited = await insert_invoice(session, c, s_x, "111", fortnox="111")
    restored = (reused, mover, waiter, with_ocr)

    async def stored() -> dict[UUID, Referenced]:
      return {i: await referenced(session, i) for i in (*restored, retaken, edited)}

    before = await stored()

    records = [
      record("301", "AG-1"),
      record("801", "E-REAL"),
      record("802", "801", invoice_date="2026-05-01"),
      record("101", "INV-101"),
      record("121", "INV-121"),
      record("111", "INV-111"),
    ]
    repair_id = uuid4()
    repaired = await repair(session, c.company_id, records, dry_run=False, correlation_id=repair_id)
    assert repaired["counts"] == {"corrected": 5, "reused_number": 1}
    logged = await events(session, c.company_id)
    assert all(isinstance(event["payload"]["seq"], int) for event in logged.values())
    # The invoice that gave the number up was written before the one that took it.
    assert logged[mover]["payload"]["seq"] < logged[waiter]["payload"]["seq"]

    # After the repair: one invoice edited by hand, and the old number of another taken by a new invoice of the same
    # supplier.
    await run(session, "UPDATE supplier_invoices SET supplier_invoice_number = 'EDITED' WHERE id = :id", id=edited)
    await insert_invoice(session, c, s_q, "121", day=date(2026, 7, 1))
    repaired_state = await stored()

    reverted_type = "SupplierInvoiceNumberCorrectionReverted"
    dry = await revert(session, c.company_id, repair_id, actor=None)
    assert picked(dry, "dry_run", "correlation_id", "reverted_correlation_id") == {
      "dry_run": True,
      "correlation_id": None,
      "reverted_correlation_id": str(repair_id),
    }
    assert dry["counts"] == {"reverted": 4, "changed_since": 1, "number_taken": 1}
    assert await stored() == repaired_state
    assert await events(session, c.company_id, reverted_type) == {}

    reverted = await revert(session, c.company_id, repair_id, dry_run=False)
    assert reverted["counts"] == dry["counts"]
    assert {UUID(row["invoice_id"]): row["outcome"] for row in reverted["rows"]} == {
      **dict.fromkeys(restored, "reverted"),
      edited: "changed_since",
      retaken: "number_taken",
    }

    # Number and payment reference exactly as before the repair; the löpnummer stays stamped.
    after = await stored()
    for invoice_id in restored:
      assert after[invoice_id][:2] == before[invoice_id][:2]
    assert after[reused] == ("301", None, "301")
    assert after[with_ocr] == ("101", "7001234", "101")
    assert await numbers(session, mover) == ("801", "801")
    assert await numbers(session, waiter) == ("802", "802")
    assert await numbers(session, edited) == ("EDITED", "111")
    assert after[retaken] == ("INV-121", None, "121")

    revert_events = await events(session, c.company_id, reverted_type)
    assert set(revert_events) == set(restored)
    for event in revert_events.values():
      assert str(event["correlation_id"]) == reverted["correlation_id"]
      assert picked(event["actor"], "type", "id") == picked(ACTOR, "type", "id")
      assert event["payload"]["reverted_correlation_id"] == str(repair_id)
    assert revert_events[reused]["causation_id"] == logged[reused]["event_id"]
    payload = revert_events[reused]["payload"]
    assert picked(payload["before"], "supplier_invoice_number", "payment_reference") == {"supplier_invoice_number": None, "payment_reference": "AG-1"}
    assert picked(payload["after"], "supplier_invoice_number", "payment_reference") == {"supplier_invoice_number": "301", "payment_reference": None}

    # Reverting again changes nothing.
    again = await revert(session, c.company_id, repair_id, dry_run=False)
    assert "reverted" not in again["counts"]
    assert len(await events(session, c.company_id, reverted_type)) == 4

  async def test_needs_a_correlation_id_and_for_a_write_an_actor_to_revert(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert await sqlstate(session, revert(session, c.company_id, None)) == "22023"
    assert await sqlstate(session, revert(session, c.company_id, uuid4(), dry_run=False, actor=None)) == "22023"

  async def test_needs_one_company_a_json_array_and_for_a_write_an_actor(self, session: AsyncSession) -> None:
    c = await seed_company(session)
    assert await sqlstate(session, repair(session, None, [])) == "22023"
    assert await sqlstate(session, repair(session, c.company_id, [], dry_run=False, actor=None)) == "22023"
    assert await sqlstate(session, repair_fortnox_supplier_invoice_numbers(session, c.company_id, {}, None, True)) == "22023"

  async def test_refuses_a_migration_reset_source_company_which_stays_frozen(self, session: AsyncSession) -> None:
    source, replacement = await seed_company(session), await seed_company(session)
    frozen = await insert_invoice(session, source, await insert_supplier(session, source), "201")
    await run(
      session,
      """INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
         VALUES (:source, :replacement, 'pg-real repair of a reset source', '{}', '{}')""",
      source=source.company_id,
      replacement=replacement.company_id,
    )
    for dry_run in (True, False):
      assert await sqlstate(session, repair(session, source.company_id, [record("201", "INV-201")], dry_run=dry_run)) == "55000"
    assert await sqlstate(session, revert(session, source.company_id, uuid4())) == "55000"
    assert await numbers(session, frozen) == ("201", None)
