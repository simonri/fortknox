"""Port of tests/pg/collection-cases.pg.test.ts: collection cases (migration 20261012030200_collection_cases.sql).

The invoice guard, one open case per invoice, the case row shape, the append-only trail, the connection guard
counting open cases (collection_obligation_counts, sql_keep), the cancel block on invoices, and the sandbox teardown
(cleanup_sandbox_user stays SQL) run against the kept triggers and constraints.

Accounted's RLS SELECT policies are the CompanyScoped hook (api.companies.scoping.company_scope, PLAN 4.2). The list
and Att göra functions are python_service RPCs not ported yet, so their cases are needs_stub:
collection_open_invoice_ids (api.invoices.collection_reads, invoicing) and collection_attention_case_ids
(api.agent.worklist_collections, agent.api.13's worklist).

Dropped under PLAN 4.1 step 4 (no roles or grants in Fortknox): the 'grants' case (role_table_grants and
has_function_privilege for authenticated/service_role/anon) and the 'write nothing' half of the members case
(authenticated had SELECT only).
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.agent.worklist_collections import collection_attention_case_ids
from api.companies.scoping import company_scope
from api.invoices.collection_reads import collection_open_invoice_ids
from api.models.platform import CollectionCase, CollectionCaseEvent
from api.tests.fixtures.pg import Seeded, as_user, insert_company_member, insert_user, refused, scalar, seed_company, step
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def run(session: AsyncSession, sql: str, **params: Any) -> None:
  await step(session, text(sql), params)


async def insert_connection(session: AsyncSession, seeded: Seeded, state: str = "active", route: str = "connect") -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO collection_connections
          (company_id, user_id, route, provider_ref, display_name, state, sub_status,
           catalogue_terms_version, consented_by, consented_at, activated_at, ladder_mode)
        VALUES (:c, :u, :route, 'acme-inkasso', 'Acme Inkasso', :state,
                CASE WHEN :state = 'connecting' THEN 'in_review' END, 'v1', :u, now(),
                CASE WHEN :state = 'active' THEN now() END, 'off')
        RETURNING id
      """),
      {"c": seeded.company_id, "u": seeded.user_id, "route": route, "state": state},
    )
  ).scalar_one()


async def insert_customer(session: AsyncSession, seeded: Seeded) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": seeded.user_id, "c": seeded.company_id},
  )
  return customer_id


async def insert_invoice(session: AsyncSession, seeded: Seeded, **cols: Any) -> UUID:
  invoice_id = uuid4()
  customer_id = cols.get("customer_id") or await insert_customer(session, seeded)
  status = cols.get("status", "sent")
  base: dict[str, Any] = {
    "id": invoice_id,
    "user_id": seeded.user_id,
    "company_id": seeded.company_id,
    "customer_id": customer_id,
    "invoice_date": date(2026, 6, 1),
    "due_date": date(2026, 6, 30),
    "currency": "SEK",
    "vat_treatment": "standard_25",
    "vat_rate": 25,
    "subtotal": 8000,
    "vat_amount": 2000,
    "total": 10000,
    "status": status,
    "invoice_number": None if status == "draft" else f"T-{str(invoice_id)[:8]}",
    **cols,
  }
  await session.execute(text(f"INSERT INTO invoices ({', '.join(base)}) VALUES ({', '.join(f':{k}' for k in base)})"), base)
  return invoice_id


async def insert_case(
  session: AsyncSession,
  company_id: UUID,
  invoice_id: UUID,
  connection_id: UUID,
  *,
  status: str = "registered",
  stage: str = "registered",
) -> UUID:
  is_open = status != "failed"
  provider_case_ref = f"ref-{uuid4()}" if status == "registered" else None
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO collection_cases
            (company_id, invoice_id, connection_id, origin, start_step, submission_status, provider_case_ref,
             stage, claim_amount, bank_check, is_open, closed_at)
          VALUES (:c, :i, :conn, 'handover', 'reminder', :status, :ref, :stage, 10000, '{"outcome":"pass"}'::jsonb, :open,
                  CASE WHEN :open THEN NULL ELSE now() END)
          RETURNING id
        """),
        {"c": company_id, "i": invoice_id, "conn": connection_id, "status": status, "ref": provider_case_ref, "stage": stage, "open": is_open},
      )
    ).scalar_one()


async def insert_event(session: AsyncSession, company_id: UUID, case_id: UUID, ref: str | None = None) -> UUID:
  async with session.begin_nested():
    return (
      await session.execute(
        text("""
          INSERT INTO collection_case_events (company_id, case_id, occurred_at, kind, label, provider_event_ref)
          VALUES (:c, :case, now(), 'letter', 'Påminnelse skickad', :ref) RETURNING id
        """),
        {"c": company_id, "case": case_id, "ref": ref},
      )
    ).scalar_one()


async def active_company(session: AsyncSession) -> tuple[Seeded, UUID]:
  seeded = await seed_company(session)
  return seeded, await insert_connection(session, seeded)


class TestCollectionCases:
  async def test_opens_a_case_only_for_an_issued_owed_customer_invoice_of_the_same_company_through_its_active_connection(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)
    ok = await insert_invoice(session, co)
    await insert_case(session, co.company_id, ok, connection)

    refused_invoices: list[tuple[str, dict[str, Any]]] = [
      ("draft", {"status": "draft"}),
      ("paid", {"status": "paid", "paid_amount": 10000, "remaining_amount": 0}),
      ("quote", {"document_type": "quote"}),
      ("self-billed", {"is_self_billed": True, "external_invoice_number": "EXT-1", "invoice_number": None}),
      ("ROT/RUT share refused by Skatteverket", {"deduction_total": 3000, "deduction_reclaimed_total": 1000}),
    ]
    for _label, cols in refused_invoices:
      invoice_id = await insert_invoice(session, co, **cols)
      async with refused(session, "COLLECTION_CASE_INVOICE_INVALID"):
        await insert_case(session, co.company_id, invoice_id, connection)

    # A credit note is not a claim.
    credit_note = await insert_invoice(session, co, credited_invoice_id=ok, total=-10000, subtotal=-8000, vat_amount=-2000)
    async with refused(session, "COLLECTION_CASE_INVOICE_INVALID"):
      await insert_case(session, co.company_id, credit_note, connection)

    # Another company's invoice, or another company's connection.
    other, other_connection = await active_company(session)
    foreign = await insert_invoice(session, other)
    async with refused(session, "COLLECTION_CASE_INVOICE_INVALID"):
      await insert_case(session, co.company_id, foreign, connection)
    mine = await insert_invoice(session, co)
    async with refused(session, "COLLECTION_CASE_CONNECTION_INVALID"):
      await insert_case(session, co.company_id, mine, other_connection)

    # A connection still in review hands nothing over.
    pending = await seed_company(session)
    connecting = await insert_connection(session, pending, "connecting")
    invoice = await insert_invoice(session, pending)
    async with refused(session, "COLLECTION_CASE_CONNECTION_INVALID"):
      await insert_case(session, pending.company_id, invoice, connecting)

  async def test_keeps_one_open_case_per_invoice_a_failed_submission_closes_its_case_and_frees_the_slot(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)
    invoice_id = await insert_invoice(session, co)
    first = await insert_case(session, co.company_id, invoice_id, connection, status="submitted")
    async with refused(session, "collection_cases_one_open_per_invoice"):
      await insert_case(session, co.company_id, invoice_id, connection)

    # Failed while still open: refused by the shape.
    async with refused(session, "collection_cases_failed_closed"):
      await session.execute(text("UPDATE collection_cases SET submission_status = 'failed' WHERE id = :id"), {"id": first})
    await run(
      session,
      """UPDATE collection_cases SET submission_status = 'failed', is_open = false, closed_at = now(),
                sync_error = 'CONNECTOR_COLLECTIONS_DEBTOR_INVALID'
          WHERE id = :id""",
      id=first,
    )
    second = await insert_case(session, co.company_id, invoice_id, connection)
    assert second != first

  async def test_enforces_the_case_shape_and_keeps_the_case_on_its_invoice(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)
    invoice_id = await insert_invoice(session, co)
    case_id = await insert_case(session, co.company_id, invoice_id, connection)
    bad = [
      ("UPDATE collection_cases SET is_open = false WHERE id = :id", "collection_cases_open_shape"),
      ("UPDATE collection_cases SET stage = 'closed_paid' WHERE id = :id", "collection_cases_closed_stage"),
      ("UPDATE collection_cases SET close_reason = 'paid' WHERE id = :id", "collection_cases_close_reason_shape"),
      ("UPDATE collection_cases SET decision_kind = 'dispute' WHERE id = :id", "collection_cases_decision_shape"),
      ("UPDATE collection_cases SET provider_case_ref = NULL WHERE id = :id", "collection_cases_registered_ref"),
      ("UPDATE collection_cases SET submission_request = '{}'::jsonb WHERE id = :id", "collection_cases_request_in_flight"),
      ("UPDATE collection_cases SET claim_amount = 0 WHERE id = :id", "check"),
      ("UPDATE collection_cases SET stage = 'sent_to_moon' WHERE id = :id", "check"),
    ]
    for sql, error in bad:
      async with refused(session, error):
        await session.execute(text(sql), {"id": case_id})
    other_invoice = await insert_invoice(session, co)
    async with refused(session, "keeps its company, invoice and connection"):
      await session.execute(text("UPDATE collection_cases SET invoice_id = :i WHERE id = :id"), {"id": case_id, "i": other_invoice})

    # A decision, then a close as paid, are valid shapes.
    await run(session, "UPDATE collection_cases SET stage = 'awaiting_decision', decision_kind = 'approve_collection_notice' WHERE id = :id", id=case_id)
    await run(
      session,
      """UPDATE collection_cases SET stage = 'closed_paid', decision_kind = NULL, is_open = false, closed_at = now(), close_reason = 'paid'
          WHERE id = :id""",
      id=case_id,
    )

  async def test_keeps_the_case_trail_append_only_one_row_per_provider_event_on_its_cases_company(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)
    invoice_id = await insert_invoice(session, co)
    case_id = await insert_case(session, co.company_id, invoice_id, connection)
    event_id = await insert_event(session, co.company_id, case_id, "prov-1")
    async with refused(session, "collection_case_events_provider_ref"):
      await insert_event(session, co.company_id, case_id, "prov-1")
    await insert_event(session, co.company_id, case_id, None)
    await insert_event(session, co.company_id, case_id, None)

    async with refused(session, "append-only"):
      await session.execute(text("UPDATE collection_case_events SET label = 'x' WHERE id = :id"), {"id": event_id})
    async with refused(session, "append-only"):
      await session.execute(text("DELETE FROM collection_case_events WHERE id = :id"), {"id": event_id})
    # The teardown flag alone does not open the window: it needs the teardown function's owner and a sandbox company.
    async with refused(session, "append-only"):
      await session.execute(text("SELECT set_config('gnubok.sandbox_cleanup', 'true', true)"))
      await session.execute(text("DELETE FROM collection_case_events WHERE id = :id"), {"id": event_id})

    other = await seed_company(session)
    async with refused(session, "belongs to its case's company"):
      await insert_event(session, other.company_id, case_id)

    # A case with a trail is not deleted (RESTRICT): the trail is the record.
    async with refused(session, "violates foreign key constraint"):
      await session.execute(text("DELETE FROM collection_cases WHERE id = :id"), {"id": case_id})

  async def test_lets_members_read_their_own_companys_cases_only(self, session: AsyncSession) -> None:
    a, connection_a = await active_company(session)
    b, connection_b = await active_company(session)
    case_a = await insert_case(session, a.company_id, await insert_invoice(session, a), connection_a)
    await insert_event(session, a.company_id, case_a)
    case_b = await insert_case(session, b.company_id, await insert_invoice(session, b), connection_b)
    await insert_event(session, b.company_id, case_b)

    member = await insert_user(session)
    await insert_company_member(session, a.company_id, member, "member")
    async with company_scope(session, member, a.company_id):
      assert list((await session.execute(select(CollectionCase.id))).scalars()) == [case_a]
      assert (await session.execute(select(func.count()).select_from(CollectionCaseEvent))).scalar_one() == 1

  @pytest.mark.needs_stub("api.invoices.collection_reads.collection_open_invoice_ids")
  async def test_collection_open_invoice_ids_lists_the_open_cases_a_member_may_see_hos_inkasso_past_delivery_a_registered_claim_included(
    self, session: AsyncSession
  ) -> None:
    co, connection = await active_company(session)
    registered_claim = await insert_invoice(session, co)
    reminded = await insert_invoice(session, co)
    preparing = await insert_invoice(session, co)
    closed = await insert_invoice(session, co)
    await insert_case(session, co.company_id, registered_claim, connection, stage="registered")
    await insert_case(session, co.company_id, reminded, connection, stage="reminder")
    await insert_case(session, co.company_id, preparing, connection, status="preparing")
    await insert_case(session, co.company_id, closed, connection, status="failed")
    other, other_connection = await active_company(session)
    await insert_case(session, other.company_id, await insert_invoice(session, other), other_connection)

    member = await insert_user(session)
    await insert_company_member(session, co.company_id, member, "viewer")
    async with as_user(session, member, co.company_id):
      rows = await collection_open_invoice_ids(session, co.company_id)
      by_invoice = {r["invoice_id"]: r for r in rows}
      assert len(rows) == 2
      # A registered claim was handed over for collection: "Hos inkasso".
      assert {k: by_invoice[registered_claim][k] for k in ("stage", "in_collection", "display_name")} == {
        "stage": "registered",
        "in_collection": True,
        "display_name": "Acme Inkasso",
      }
      assert {k: by_invoice[reminded][k] for k in ("stage", "in_collection")} == {"stage": "reminder", "in_collection": True}
      # RLS: another company's id answers nothing.
      assert await collection_open_invoice_ids(session, other.company_id) == []

  @pytest.mark.needs_stub("api.agent.worklist_collections.collection_attention_case_ids")
  async def test_collection_attention_case_ids_a_refused_handover_until_a_new_one_or_the_invoice_is_settled_an_open_case_with_a_sync_error(
    self, session: AsyncSession
  ) -> None:
    co, connection = await active_company(session)
    refused_invoice = await insert_invoice(session, co)
    failed = await insert_case(session, co.company_id, refused_invoice, connection, status="failed")
    sync_invoice = await insert_invoice(session, co)
    sync_case = await insert_case(session, co.company_id, sync_invoice, connection)
    await run(session, "UPDATE collection_cases SET sync_error = 'CONNECTOR_UNREACHABLE' WHERE id = :id", id=sync_case)

    async def attention() -> list[dict[str, Any]]:
      rows = await collection_attention_case_ids(session, co.company_id)
      return sorted(({"case_id": r["case_id"], "reason": r["reason"]} for r in rows), key=lambda r: r["reason"])

    assert await attention() == [{"case_id": failed, "reason": "submission_failed"}, {"case_id": sync_case, "reason": "sync_error"}]

    # A new handover of the refused invoice clears it; so does a good read.
    await insert_case(session, co.company_id, refused_invoice, connection, status="submitted")
    await run(session, "UPDATE collection_cases SET sync_error = NULL WHERE id = :id", id=sync_case)
    assert await attention() == []

    # A refused handover of an invoice that was paid meanwhile asks nothing.
    paid_invoice = await insert_invoice(session, co)
    await insert_case(session, co.company_id, paid_invoice, connection, status="failed")
    assert len(await attention()) == 1
    await run(session, "UPDATE invoices SET status = 'paid', paid_amount = total, remaining_amount = 0, paid_at = now() WHERE id = :id", id=paid_invoice)
    assert await attention() == []

  async def test_counts_submitted_and_registered_cases_as_obligations_so_the_connection_cannot_end_under_them(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)

    async def open_cases() -> int:
      return await scalar(session, "SELECT open_cases FROM collection_obligation_counts(:c)", c=co.company_id)

    preparing_case = await insert_case(session, co.company_id, await insert_invoice(session, co), connection, status="preparing")
    assert await open_cases() == 0

    await run(session, "UPDATE collection_cases SET submission_status = 'submitted' WHERE id = :id", id=preparing_case)
    assert await open_cases() == 1
    end = text("UPDATE collection_connections SET state = 'disconnected', ended_at = now(), ended_by = :u WHERE id = :id")
    async with refused(session, "COLLECTIONS_DISCONNECT_BLOCKED: 1 open cases"):
      await session.execute(end, {"id": connection, "u": co.user_id})

    await run(
      session,
      """UPDATE collection_cases SET submission_status = 'registered', provider_case_ref = 'r-1', stage = 'closed_other',
                is_open = false, closed_at = now(), close_reason = 'withdrawn'
          WHERE id = :id""",
      id=preparing_case,
    )
    assert await open_cases() == 0
    await session.execute(end, {"id": connection, "u": co.user_id})

  async def test_refuses_to_cancel_an_invoice_while_it_has_an_open_case(self, session: AsyncSession) -> None:
    co, connection = await active_company(session)
    invoice_id = await insert_invoice(session, co)
    case_id = await insert_case(session, co.company_id, invoice_id, connection)
    async with refused(session, "COLLECTION_CASE_OPEN"):
      await session.execute(text("UPDATE invoices SET status = 'cancelled' WHERE id = :id"), {"id": invoice_id})

    await run(
      session,
      "UPDATE collection_cases SET stage = 'closed_other', is_open = false, closed_at = now(), close_reason = 'withdrawn' WHERE id = :id",
      id=case_id,
    )
    # Past the case, the guard is out of the way (whatever else invoices allow).
    assert await scalar(session, "SELECT count(*) FROM collection_cases WHERE invoice_id = :i AND is_open", i=invoice_id) == 0

  async def test_tears_down_with_a_sandbox_company_and_leaves_a_real_one_next_to_it_alone(self, session: AsyncSession) -> None:
    sandbox = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, true)", u=sandbox.user_id, c=sandbox.company_id)
    sandbox_connection = await insert_connection(session, sandbox, "active", "fake")
    sandbox_case = await insert_case(session, sandbox.company_id, await insert_invoice(session, sandbox), sandbox_connection)
    await insert_event(session, sandbox.company_id, sandbox_case, "fake:1")
    await insert_event(session, sandbox.company_id, sandbox_case, None)
    operation = await scalar(
      session,
      """INSERT INTO pending_operations (user_id, company_id, operation_type, title)
         VALUES (:u, :c, 'collection_case_action', 'Pausa ärendet') RETURNING id""",
      u=sandbox.user_id,
      c=sandbox.company_id,
    )
    await run(session, "UPDATE collection_cases SET pending_operation_id = :op WHERE id = :id", id=sandbox_case, op=operation)

    real = await seed_company(session)
    await run(session, "INSERT INTO company_settings (user_id, company_id, is_sandbox) VALUES (:u, :c, false)", u=real.user_id, c=real.company_id)
    real_connection = await insert_connection(session, real)
    real_case = await insert_case(session, real.company_id, await insert_invoice(session, real), real_connection)
    await insert_event(session, real.company_id, real_case)

    await session.execute(text("SELECT cleanup_sandbox_user(:u)"), {"u": sandbox.user_id})

    left = await scalar(
      session,
      """SELECT (SELECT count(*) FROM collection_cases WHERE company_id = :c)
              + (SELECT count(*) FROM collection_case_events WHERE company_id = :c)
              + (SELECT count(*) FROM collection_connections WHERE company_id = :c)""",
      c=sandbox.company_id,
    )
    assert left == 0
    assert await scalar(session, "SELECT count(*) FROM collection_case_events WHERE case_id = :id", id=real_case) == 1
