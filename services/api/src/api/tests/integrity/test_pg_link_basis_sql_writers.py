"""Port of tests/pg/link-basis-sql-writers.pg.test.ts: the link writers that record their link basis through
resolve_link_basis (20261016180100), all python_service RPCs in Fortknox:

  20261016180200 bulk_book_transactions        api.transactions.bulk_book.bulk_book_transactions_rpc
  20261016180300 match_batch_allocate          api.reconciliation.match_batch_allocate.match_batch_allocate
  20261016180400 create_expense_payout_batch   api.expenses.payout_batch_rpc.create_expense_payout_batch
  20261016180500 link_invoice_to_voucher       api.invoices.voucher_matching.link_invoice_to_voucher_rpc
  20261016180600 relink_stranded_transactions  api.transactions.stranded_relink.relink_stranded_transactions (a rule)
  20261016180700 create_document_version       api.documents.service.create_document_version (carries the basis)

For each writer: the basis it records for a person (no actor, or 'user'), an API key or MCP connector
(client_asserted) and cron (system_derived), and that the booking itself commits exactly as before when the actor
setting is missing or garbage.

The SQL took the actor as p_actor_type / p_actor_label and fell back to gnubok.actor_type. Fortknox carries the passed
actor as the commit actor (run_with_actor, which commit_journal_entry stamps) and the setting as the transaction's
app.actor_type (PLAN 4.1 step 3); a person is the member's session (as_user), the service role no session context.

The Python ports were made at the previous pin and do not write link_basis yet: each case that reads a basis is
behind_pin on its writer's open delta chunk (strict xfail until it closes). The refusal cases that predate the link
basis, and the create_document_version case without a basis, run. The six "keeps its signature, SECURITY
DEFINER/INVOKER, search_path, grants and comment" cases are dropped: python_service ports have no SQL function
(PLAN 4.1 step 4).
"""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.db.context import DBContext, current_db_context, set_session_context
from api.documents.service import create_document_version
from api.expenses.payout_batch_rpc import create_expense_payout_batch
from api.invoices.voucher_matching import link_invoice_to_voucher_rpc
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.tests.fixtures.pg import Line, Seeded, as_user, insert_cash_account, insert_posted_journal_entry, insert_transaction, seed_company
from api.tests.port_manifest import behind_pin
from api.transactions.bulk_book import bulk_book_transactions_rpc
from api.transactions.stranded_relink import relink_stranded_transactions
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = Decimal
IDS = ARRAY(PG_UUID(as_uuid=True))

bulk_book_pin = behind_pin("db_objects", "function:bulk_book_transactions", "bulk_book_transactions records the link basis")
match_batch_pin = behind_pin("db_objects", "function:match_batch_allocate", "match_batch_allocate records the link basis")
payout_pin = behind_pin("db_objects", "function:create_expense_payout_batch", "create_expense_payout_batch records the link basis")
link_invoice_pin = behind_pin("db_objects", "function:link_invoice_to_voucher", "link_invoice_to_voucher records the link basis")
relink_pin = behind_pin("db_objects", "function:relink_stranded_transactions", "relink_stranded_transactions records its rule")
document_version_pin = behind_pin("db_objects", "function:create_document_version", "create_document_version carries the link basis")


def matches(actual: Any, expected: Any) -> bool:
  """toMatchObject: every expected key present and equal, numbers compared as decimals."""
  if isinstance(expected, Mapping):
    return isinstance(actual, Mapping) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
  if isinstance(expected, (int, float, Decimal)) and not isinstance(expected, bool):
    return isinstance(actual, (int, float, Decimal)) and not isinstance(actual, bool) and D(str(actual)) == D(str(expected))
  return actual == expected


async def rows_of(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  statement = text(sql)
  for name, value in params.items():
    if isinstance(value, list):
      statement = statement.bindparams(bindparam(name, type_=IDS))
  return [dict(r) for r in (await session.execute(statement, params)).mappings()]


@asynccontextmanager
async def person(session: AsyncSession, owner: Seeded) -> AsyncIterator[None]:
  """Accounted's withUserContext: the member's own session."""
  async with as_user(session, owner.user_id, owner.company_id):
    yield


async def actor_setting(session: AsyncSession, value: str) -> None:
  """gnubok.actor_type set by an enclosing SQL caller: the session context's actor type, which every transaction and
  savepoint starts with as app.actor_type (a bare set_config would not outlive the RPC's own savepoint)."""
  ctx = current_db_context(session) or DBContext()
  await set_session_context(session, replace(ctx, actor_type=value or None))  # type: ignore[arg-type]


@asynccontextmanager
async def service(session: AsyncSession, actor_type: str | None = None) -> AsyncIterator[None]:
  """Accounted's runAsServiceRole: no member session. match_batch_allocate's port admits that door only for a system
  or cron context (its _caller), so its calls name one."""
  await set_session_context(session, DBContext(actor_type=actor_type))  # type: ignore[arg-type]
  try:
    yield
  finally:
    await set_session_context(session, DBContext())


async def with_actor[T](actor_type: str | None, label: str | None, fn: Any) -> Any:
  """p_actor_type / p_actor_label: the commit actor of the call; None runs the call without one."""
  if actor_type is None:
    return await fn()
  return await run_with_actor(CommitActor(actor_type, label), fn)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# bulk_book_transactions
# ---------------------------------------------------------------------------


async def seed_tenant(session: AsyncSession) -> tuple[Seeded, UUID]:
  """A company with a Stripe balance (1686) and a fee account, as the bulk-book suites use."""
  tenant = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      SELECT :u, :c, n, name, cls, atype, nbal, true
      FROM (VALUES
        ('1686', 'Fordringar för kontokort och kuponger', 1, 'asset',   'debit'),
        ('6570', 'Bankkostnader',                         6, 'expense', 'debit')
      ) AS t(n, name, cls, atype, nbal)
      ON CONFLICT DO NOTHING
    """),
    {"u": tenant.user_id, "c": tenant.company_id},
  )
  stripe = await insert_cash_account(session, tenant.company_id, "1686", source="manual")
  return tenant, stripe


async def fee_row(session: AsyncSession, tenant: Seeded, stripe: UUID, amount: Decimal | int, on: date = date(2026, 9, 17)) -> UUID:
  return await insert_transaction(session, tenant.company_id, tenant.user_id, amount=amount, transaction_date=on, cash_account_id=stripe)


async def fee_voucher(session: AsyncSession, tenant: Seeded, total: Decimal | int, voucher_number: int = 1) -> UUID:
  """A posted fee verifikat (debit 6570, credit 1686) in series B, so series A numbering stays the RPC's."""
  return await insert_posted_journal_entry(
    session,
    tenant,
    entry_date=date(2026, 9, 30),
    voucher_series="B",
    voucher_number=voucher_number,
    description="Stripe avgifter",
    lines=(Line("6570", debit_amount=total), Line("1686", credit_amount=total)),
  )


def new_fee_entry(total: Decimal | int) -> dict[str, Any]:
  """The samlingsverifikat payload for expense rows summing to -total on 1686."""
  return {
    "description": "Stripe-avgifter",
    "lines": [
      {"account_number": "6570", "debit_amount": total, "credit_amount": 0, "currency": "SEK"},
      {"account_number": "1686", "debit_amount": 0, "credit_amount": total, "currency": "SEK"},
    ],
  }


async def pin_document(session: AsyncSession, tenant: Seeded, tx_id: UUID) -> UUID:
  """An unlinked underlag pinned to the bank row, as /attach-document leaves it."""
  doc_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash, upload_source)
      VALUES (:id, :u, :c, 'kvitto.pdf', 'application/pdf', 100, :path, repeat('b', 64), 'file_upload')
    """),
    {"id": doc_id, "u": tenant.user_id, "c": tenant.company_id, "path": f"documents/{tenant.company_id}/{doc_id}.pdf"},
  )
  await session.execute(text("UPDATE transactions SET document_id = :d WHERE id = :t"), {"t": tx_id, "d": doc_id})
  return doc_id


async def bulk_book(
  session: AsyncSession,
  tenant: Seeded,
  tx_ids: Sequence[UUID],
  *,
  existing: UUID | None = None,
  new_entry: dict[str, Any] | None = None,
  actor_type: str | None = None,
  actor_label: str | None = None,
  setting: str | None = None,
) -> dict[str, Any]:
  if setting is not None:
    await actor_setting(session, setting)
  return await with_actor(
    actor_type,
    actor_label,
    lambda: bulk_book_transactions_rpc(session, [str(t) for t in tx_ids], str(existing) if existing else None, new_entry, tenant.company_id, tenant.user_id),
  )


async def link_state(session: AsyncSession, journal_entry_id: Any, tx_ids: Sequence[UUID]) -> dict[str, list[dict[str, Any]]]:
  links = await rows_of(
    session,
    """
    SELECT transaction_id, allocated_amount, link_basis, link_evidence FROM transaction_voucher_links
     WHERE journal_entry_id = :e AND role = 'bank_line' ORDER BY transaction_id
    """,
    e=UUID(str(journal_entry_id)),
  )
  rows = await rows_of(session, "SELECT id, journal_entry_id, link_basis, link_evidence FROM transactions WHERE id = ANY(:ids) ORDER BY id", ids=list(tx_ids))
  return {"links": links, "rows": rows}


async def entry_state(session: AsyncSession, journal_entry_id: Any) -> dict[str, Any]:
  entry = await rows_of(
    session,
    "SELECT status, voucher_series, voucher_number, committed_actor_type, committed_actor_label FROM journal_entries WHERE id = :e",
    e=UUID(str(journal_entry_id)),
  )
  lines = await rows_of(
    session,
    "SELECT account_number, debit_amount AS debit, credit_amount AS credit FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order",
    e=UUID(str(journal_entry_id)),
  )
  return {"entry": entry[0], "lines": lines}


def as_uuid(value: Any) -> UUID:
  return UUID(str(value))


class TestBulkBookTransactions:
  @bulk_book_pin
  async def test_a_person_linking_rows_to_a_posted_verifikat_user_confirmed_on_every_link_row(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fees = [await fee_row(session, tenant, stripe, D("-3.25")), await fee_row(session, tenant, stripe, D("-4.5"))]
    voucher = await fee_voucher(session, tenant, D("7.75"))

    async with person(session, tenant):
      r = await bulk_book(session, tenant, fees, existing=voucher)
    assert matches(r, {"ok": True, "mode": "link_existing", "linked_tx_count": 2, "tx_sum": D("-7.75")})
    state = await link_state(session, voucher, fees)

    assert [[link["link_basis"], link["link_evidence"]] for link in state["links"]] == [["user_confirmed", None], ["user_confirmed", None]]
    # Several rows on one verifikat: the junction carries the link, the pointers stay empty.
    assert [[row["journal_entry_id"], row["link_basis"]] for row in state["rows"]] == [[None, None], [None, None]]

  @bulk_book_pin
  async def test_one_row_linked_the_pointer_carries_the_same_basis_as_its_link_row(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -9)
    voucher = await fee_voucher(session, tenant, 9)

    async with person(session, tenant):
      r = await bulk_book(session, tenant, [fee], existing=voucher, actor_type="user", actor_label="anna@example.se")
    assert matches(r, {"ok": True, "mode": "link_existing", "linked_tx_count": 1})
    state = await link_state(session, voucher, [fee])

    assert state["links"] == [{"transaction_id": fee, "allocated_amount": -9, "link_basis": "user_confirmed", "link_evidence": None}]
    assert state["rows"] == [{"id": fee, "journal_entry_id": voucher, "link_basis": "user_confirmed", "link_evidence": None}]

  @bulk_book_pin
  async def test_a_person_booking_a_samlingsverifikat_user_created_the_pinned_underlag_system_derived(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -12)
    doc = await pin_document(session, tenant, fee)

    async with person(session, tenant):
      r = await bulk_book(session, tenant, [fee], new_entry=new_fee_entry(12))
    entry_id = as_uuid(r["journal_entry_id"])
    docs = await rows_of(session, "SELECT journal_entry_id, link_basis, link_evidence FROM document_attachments WHERE id = :d", d=doc)
    state = await link_state(session, entry_id, [fee])
    entry = await entry_state(session, entry_id)

    assert matches(r, {"ok": True, "mode": "create_new", "voucher_series": "A", "voucher_number": 1, "linked_tx_count": 1, "docs_linked": 1})
    assert state["links"] == [{"transaction_id": fee, "allocated_amount": -12, "link_basis": "user_created", "link_evidence": None}]
    assert state["rows"] == [{"id": fee, "journal_entry_id": entry_id, "link_basis": "user_created", "link_evidence": None}]
    assert docs[0] == {"journal_entry_id": entry_id, "link_basis": "system_derived", "link_evidence": {"rule_id": "bank_row_document_pin"}}
    assert matches(entry["entry"], {"status": "posted", "voucher_series": "A", "voucher_number": 1})

  @bulk_book_pin
  async def test_an_api_key_booking_through_the_v1_door_client_asserted(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fees = [await fee_row(session, tenant, stripe, -5), await fee_row(session, tenant, stripe, -6)]

    r = await bulk_book(session, tenant, fees, new_entry=new_fee_entry(11), actor_type="api_key", actor_label="Bokföringsagent")
    state = await link_state(session, r["journal_entry_id"], fees)
    entry = await entry_state(session, r["journal_entry_id"])

    assert matches(r, {"ok": True, "mode": "create_new", "voucher_number": 1, "linked_tx_count": 2})
    assert [link["link_basis"] for link in state["links"]] == ["client_asserted", "client_asserted"]
    assert matches(entry["entry"], {"committed_actor_type": "api_key", "committed_actor_label": "Bokföringsagent"})

  @bulk_book_pin
  async def test_an_mcp_connector_linking_a_row_client_asserted_on_the_link_row_and_the_pointer(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -7)
    voucher = await fee_voucher(session, tenant, 7)

    r = await bulk_book(session, tenant, [fee], existing=voucher, actor_type="mcp_oauth", actor_label="Claude")
    assert matches(r, {"ok": True, "mode": "link_existing"})
    state = await link_state(session, voucher, [fee])

    assert [link["link_basis"] for link in state["links"]] == ["client_asserted"]
    assert [row["link_basis"] for row in state["rows"]] == ["client_asserted"]

  @bulk_book_pin
  async def test_cron_system_derived(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -8)

    r = await bulk_book(session, tenant, [fee], new_entry=new_fee_entry(8), actor_type="cron", actor_label="cron.test")
    assert matches(r, {"ok": True, "mode": "create_new"})
    state = await link_state(session, r["journal_entry_id"], [fee])

    assert [link["link_basis"] for link in state["links"]] == ["system_derived"]
    assert [row["link_basis"] for row in state["rows"]] == ["system_derived"]

  @bulk_book_pin
  async def test_reads_the_actor_an_enclosing_sql_caller_set_when_none_is_passed(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -4)
    voucher = await fee_voucher(session, tenant, 4)

    r = await bulk_book(session, tenant, [fee], existing=voucher, setting="service_account")
    assert matches(r, {"ok": True})
    state = await link_state(session, voucher, [fee])

    assert [link["link_basis"] for link in state["links"]] == ["client_asserted"]

  @bulk_book_pin
  async def test_with_the_actor_missing_or_garbage_books_exactly_as_before(self, session: AsyncSession) -> None:
    tenant, stripe = await seed_tenant(session)
    first = [await fee_row(session, tenant, stripe, D("-3.25")), await fee_row(session, tenant, stripe, D("-4.5"))]
    second = await fee_row(session, tenant, stripe, -10)
    link_rows = [await fee_row(session, tenant, stripe, -2, date(2026, 9, 3)), await fee_row(session, tenant, stripe, -3, date(2026, 10, 2))]
    one_more = await fee_row(session, tenant, stripe, -6, date(2026, 9, 20))
    voucher = await fee_voucher(session, tenant, 5)
    voucher2 = await fee_voucher(session, tenant, 6, 2)

    async with person(session, tenant):
      # No actor and no setting: the plain session call.
      a = await bulk_book(session, tenant, first, new_entry=new_fee_entry(D("7.75")))
      b = await bulk_book(session, tenant, [second], new_entry=new_fee_entry(10))
      # A garbage setting left by an enclosing caller, and a garbage actor passed in: neither is an actor the helper
      # knows, the door stands.
      c = await bulk_book(session, tenant, link_rows, existing=voucher, setting="x'; DROP TABLE y; --")
      d = await bulk_book(session, tenant, [one_more], existing=voucher2, setting="", actor_type="not-an-actor")

    assert matches(
      a, {"ok": True, "mode": "create_new", "voucher_series": "A", "voucher_number": 1, "linked_tx_count": 2, "tx_sum": D("-7.75"), "docs_linked": 0}
    )
    assert matches(b, {"ok": True, "mode": "create_new", "voucher_series": "A", "voucher_number": 2, "linked_tx_count": 1, "tx_sum": -10})
    assert matches(c, {"ok": True, "mode": "link_existing", "voucher_series": "B", "voucher_number": 1, "linked_tx_count": 2, "tx_sum": -5})
    assert matches(d, {"ok": True, "mode": "link_existing", "linked_tx_count": 1, "tx_sum": -6})

    for entry_id, total in ((a["journal_entry_id"], D("7.75")), (b["journal_entry_id"], D(10))):
      state = await entry_state(session, entry_id)
      assert matches(state["entry"], {"status": "posted", "committed_actor_type": None, "committed_actor_label": None})
      assert state["lines"] == [{"account_number": "6570", "debit": total, "credit": 0}, {"account_number": "1686", "debit": 0, "credit": total}]
      assert sum(line["debit"] for line in state["lines"]) == sum(line["credit"] for line in state["lines"])

    links_a = await link_state(session, a["journal_entry_id"], first)
    links_b = await link_state(session, b["journal_entry_id"], [second])
    links_c = await link_state(session, voucher, link_rows)
    links_d = await link_state(session, voucher2, [one_more])
    assert sorted([link["allocated_amount"], link["link_basis"]] for link in links_a["links"]) == [[D("-4.5"), "user_created"], [D("-3.25"), "user_created"]]
    assert links_b["links"] == [{"transaction_id": second, "allocated_amount": -10, "link_basis": "user_created", "link_evidence": None}]
    assert matches(links_b["rows"][0], {"journal_entry_id": as_uuid(b["journal_entry_id"]), "link_basis": "user_created"})
    assert sorted([link["allocated_amount"], link["link_basis"]] for link in links_c["links"]) == [[-3, "user_confirmed"], [-2, "user_confirmed"]]
    assert [link["link_basis"] for link in links_d["links"]] == ["user_confirmed"]
    assert matches(links_d["rows"][0], {"journal_entry_id": voucher2, "link_basis": "user_confirmed"})

  @bulk_book_pin
  async def test_a_garbage_setting_still_stops_a_new_verifikat_where_it_always_did(self, session: AsyncSession) -> None:
    # write_audit_log copies the actor setting onto the audit row of the journal_entries insert, and
    # audit_log_actor_type_check refuses an unknown value. That refusal predates the link basis and comes first; the
    # helper is never reached and nothing is written.
    tenant, stripe = await seed_tenant(session)
    fee = await fee_row(session, tenant, stripe, -9)

    error: str | None = None
    async with person(session, tenant):
      try:
        async with session.begin_nested():
          await bulk_book(session, tenant, [fee], new_entry=new_fee_entry(9), setting="garbage")
      except (DBAPIError, BookkeepingDatabaseError) as err:
        error = str(err)
    links = await rows_of(session, "SELECT count(*)::int AS n FROM transaction_voucher_links WHERE transaction_id = :t", t=fee)

    assert error is not None and "audit_log_actor_type_check" in error
    assert links[0]["n"] == 0


# ---------------------------------------------------------------------------
# match_batch_allocate, link_invoice_to_voucher, create_expense_payout_batch
# ---------------------------------------------------------------------------

_seq = iter(range(1, 1_000_000))


def next_seq() -> int:
  return next(_seq)


async def sek_supplier_invoice(session: AsyncSession, owner: Seeded, total: Decimal | int) -> UUID:
  supplier_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country, default_payment_terms, default_currency)
      VALUES (:id, :u, :c, 'Leverantör AB', 'swedish_business', 'SE', 30, 'SEK')
    """),
    {"id": supplier_id, "u": owner.user_id, "c": owner.company_id},
  )
  invoice_id = uuid4()
  arrival = next_seq()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number,
         invoice_date, due_date, received_date, status, currency, exchange_rate,
         subtotal, vat_amount, total, paid_amount, remaining_amount,
         vat_treatment, reverse_charge, is_credit_note)
      VALUES (:id, :u, :c, :s, :arrival, :number, '2026-04-01', '2026-05-01', '2026-04-01', 'approved', 'SEK', NULL,
              :total, 0, :total, 0, :total, 'standard_25', false, false)
    """),
    {"id": invoice_id, "u": owner.user_id, "c": owner.company_id, "s": supplier_id, "arrival": arrival, "number": f"LF-{arrival}", "total": total},
  )
  return invoice_id


async def sek_customer_invoice(session: AsyncSession, owner: Seeded, total: Decimal | int) -> UUID:
  customer_id = uuid4()
  await session.execute(
    text("INSERT INTO customers (id, user_id, company_id, name, customer_type) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business')"),
    {"id": customer_id, "u": owner.user_id, "c": owner.company_id},
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO invoices
        (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date,
         currency, exchange_rate, subtotal, vat_amount, total, total_sek,
         vat_treatment, vat_rate, status, paid_amount, remaining_amount)
      VALUES (:id, :u, :c, :customer, :number, '2026-04-01', '2026-05-01',
              'SEK', NULL, :total, 0, :total, :total, 'standard_25', 25, 'sent', 0, :total)
    """),
    {"id": invoice_id, "u": owner.user_id, "c": owner.company_id, "customer": customer_id, "number": f"F-{next_seq()}", "total": total},
  )
  return invoice_id


async def bank_row(session: AsyncSession, owner: Seeded, amount: Decimal | int, on: date = date(2026, 6, 5)) -> UUID:
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category)
      VALUES (:id, :u, :c, :d, 'Bank transfer', :amount, 'SEK', 'uncategorized')
    """),
    {"id": tx_id, "u": owner.user_id, "c": owner.company_id, "d": on, "amount": amount},
  )
  return tx_id


async def tx_link(session: AsyncSession, tx_id: UUID) -> dict[str, Any]:
  return (await rows_of(session, "SELECT journal_entry_id, link_basis, link_evidence FROM transactions WHERE id = :t", t=tx_id))[0]


async def balanced(session: AsyncSession, journal_entry_id: Any) -> dict[str, Any]:
  return (
    await rows_of(
      session,
      """
      SELECT je.status, je.voucher_number, je.committed_actor_type, SUM(l.debit_amount) AS debit, SUM(l.credit_amount) AS credit
        FROM journal_entries je JOIN journal_entry_lines l ON l.journal_entry_id = je.id
       WHERE je.id = :e GROUP BY je.id
      """,
      e=as_uuid(journal_entry_id),
    )
  )[0]


async def match_batch(session: AsyncSession, owner: Seeded, tx_id: UUID, allocations: list[dict[str, Any]], actor_type: str | None = None) -> dict[str, Any]:
  return await with_actor(actor_type, None, lambda: match_batch_allocate(session, tx_id, allocations, owner.company_id, owner.user_id))


class TestMatchBatchAllocate:
  @match_batch_pin
  async def test_a_person_allocating_a_bank_row_across_two_customer_invoices_user_confirmed_everywhere(self, session: AsyncSession) -> None:
    # Income against one invoice and an outgoing refund are different directions; allocate one income row across two
    # customer invoices.
    owner = await seed_company(session)
    invoices = [await sek_customer_invoice(session, owner, 600), await sek_customer_invoice(session, owner, 400)]
    tx = await bank_row(session, owner, 1000)

    async with person(session, owner):
      r = await match_batch(
        session,
        owner,
        tx,
        [
          {"kind": "customer_invoice", "invoice_id": str(invoices[0]), "amount": 600},
          {"kind": "customer_invoice", "invoice_id": str(invoices[1]), "amount": 400},
        ],
        actor_type="user",
      )
    payments = await rows_of(
      session,
      "SELECT amount, journal_entry_id, transaction_id, link_basis, link_evidence FROM invoice_payments WHERE invoice_id = ANY(:ids) ORDER BY amount DESC",
      ids=invoices,
    )
    entry_id = as_uuid(r["journal_entry_id"])

    assert matches(r, {"ok": True, "voucher_number": 1})
    assert payments == [
      {"amount": 600, "journal_entry_id": entry_id, "transaction_id": tx, "link_basis": "user_confirmed", "link_evidence": None},
      {"amount": 400, "journal_entry_id": entry_id, "transaction_id": tx, "link_basis": "user_confirmed", "link_evidence": None},
    ]
    assert await tx_link(session, tx) == {"journal_entry_id": entry_id, "link_basis": "user_confirmed", "link_evidence": None}
    assert matches(await balanced(session, entry_id), {"status": "posted", "voucher_number": 1, "committed_actor_type": "user", "debit": 1000, "credit": 1000})

  @match_batch_pin
  async def test_an_api_key_client_asserted_on_the_supplier_payment_row_and_the_pointer(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    si = await sek_supplier_invoice(session, owner, 2000)
    tx = await bank_row(session, owner, -2000)

    async with service(session, "system"):
      r = await match_batch(session, owner, tx, [{"kind": "supplier_invoice", "supplier_invoice_id": str(si), "amount": 2000}], actor_type="api_key")
    payments = await rows_of(session, "SELECT link_basis FROM supplier_invoice_payments WHERE supplier_invoice_id = :s", s=si)

    assert matches(r, {"ok": True})
    assert payments == [{"link_basis": "client_asserted"}]
    assert (await tx_link(session, tx))["link_basis"] == "client_asserted"

  @match_batch_pin
  async def test_cron_system_derived_no_actor_at_all_user_confirmed_booked_as_before(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    first = await sek_supplier_invoice(session, owner, 300)
    second = await sek_supplier_invoice(session, owner, 700)
    tx_cron = await bank_row(session, owner, -300)
    tx_none = await bank_row(session, owner, -700)

    async with service(session, "system"):
      cron = await match_batch(session, owner, tx_cron, [{"kind": "supplier_invoice", "supplier_invoice_id": str(first), "amount": 300}], actor_type="cron")
      none = await match_batch(session, owner, tx_none, [{"kind": "supplier_invoice", "supplier_invoice_id": str(second), "amount": 700}])
    payments = await rows_of(
      session,
      "SELECT supplier_invoice_id, amount, link_basis FROM supplier_invoice_payments WHERE supplier_invoice_id = ANY(:ids) ORDER BY amount",
      ids=[first, second],
    )

    assert matches(cron, {"ok": True, "voucher_number": 1})
    assert matches(none, {"ok": True, "voucher_number": 2})
    assert payments == [
      {"supplier_invoice_id": first, "amount": 300, "link_basis": "system_derived"},
      {"supplier_invoice_id": second, "amount": 700, "link_basis": "user_confirmed"},
    ]
    assert (await tx_link(session, tx_cron))["link_basis"] == "system_derived"
    assert (await tx_link(session, tx_none))["link_basis"] == "user_confirmed"
    assert matches(await balanced(session, none["journal_entry_id"]), {"status": "posted", "committed_actor_type": None, "debit": 700, "credit": 700})


async def paid_voucher(session: AsyncSession, owner: Seeded, amount: Decimal | int, voucher_number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    owner,
    entry_date=date(2026, 5, 5),
    voucher_series="B",
    voucher_number=voucher_number,
    lines=(Line("1930", debit_amount=amount), Line("1510", credit_amount=amount)),
  )


async def payment_rows(session: AsyncSession, invoice_id: UUID) -> list[dict[str, Any]]:
  return await rows_of(session, "SELECT amount, journal_entry_id, link_basis, link_evidence FROM invoice_payments WHERE invoice_id = :i", i=invoice_id)


async def link_invoice(
  session: AsyncSession, owner: Seeded, invoice_id: UUID, voucher: UUID, actor_type: str | None = None, label: str | None = None
) -> dict[str, Any]:
  return await with_actor(actor_type, label, lambda: link_invoice_to_voucher_rpc(session, invoice_id, voucher, owner.user_id, owner.company_id))


class TestLinkInvoiceToVoucher:
  @link_invoice_pin
  async def test_a_person_an_api_key_cron_and_the_five_argument_call_each_record_their_basis(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    invoices = [await sek_customer_invoice(session, owner, t) for t in (1000, 1100, 1200, 1300)]
    vouchers = [await paid_voucher(session, owner, t, n) for n, t in enumerate((1000, 1100, 1200, 1300), start=1)]

    async with person(session, owner):
      r = await link_invoice(session, owner, invoices[0], vouchers[0], "user", "anna@example.se")
    assert matches(r, {"ok": True, "invoice_status": "paid", "payment_amount": 1000})
    assert await payment_rows(session, invoices[0]) == [
      {"amount": 1000, "journal_entry_id": vouchers[0], "link_basis": "user_confirmed", "link_evidence": None}
    ]

    assert (await link_invoice(session, owner, invoices[1], vouchers[1], "api_key", "Bokföringsagent"))["ok"] is True
    assert (await link_invoice(session, owner, invoices[2], vouchers[2], "cron", "cron.test"))["ok"] is True
    # The five-argument call an older deploy sends: no actor anywhere.
    assert matches(await link_invoice(session, owner, invoices[3], vouchers[3]), {"ok": True, "invoice_status": "paid"})

    assert await payment_rows(session, invoices[1]) == [
      {"amount": 1100, "journal_entry_id": vouchers[1], "link_basis": "client_asserted", "link_evidence": None}
    ]
    assert await payment_rows(session, invoices[2]) == [
      {"amount": 1200, "journal_entry_id": vouchers[2], "link_basis": "system_derived", "link_evidence": None}
    ]
    assert await payment_rows(session, invoices[3]) == [
      {"amount": 1300, "journal_entry_id": vouchers[3], "link_basis": "user_confirmed", "link_evidence": None}
    ]


async def payout_tenant(session: AsyncSession) -> Seeded:
  owner = await seed_company(session)
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '1930', 'Företagskonto', 1, 'asset', 'debit', true),
             (:u, :c, '2893', 'Skuld till aktieägare', 2, 'liability', 'credit', true)
      ON CONFLICT DO NOTHING
    """),
    {"u": owner.user_id, "c": owner.company_id},
  )
  return owner


async def expense_claim(session: AsyncSession, owner: Seeded, amount: Decimal | int) -> UUID:
  claim_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO expense_claims
        (id, company_id, user_id, claimant_name, description, expense_date, amount_sek, vat_sek, expense_account, liability_account, status)
      VALUES (:id, :c, :u, 'Ägare', 'Kvitto', '2026-08-25', :amount, 0, '5410', '2893', 'registered')
    """),
    {"id": claim_id, "c": owner.company_id, "u": owner.user_id, "amount": amount},
  )
  return claim_id


async def payout(session: AsyncSession, owner: Seeded, claim_id: UUID, tx_id: UUID | None, actor_type: str | None = None) -> dict[str, Any]:
  return await with_actor(
    actor_type,
    None,
    lambda: create_expense_payout_batch(
      session, owner.company_id, [str(claim_id)], "2026-08-31", "1930", user_id=owner.user_id, transaction_id=str(tx_id) if tx_id else None
    ),
  )


class TestCreateExpensePayoutBatch:
  @payout_pin
  async def test_a_person_matching_the_payout_to_its_bank_row_user_confirmed_on_the_pointer(self, session: AsyncSession) -> None:
    owner = await payout_tenant(session)
    claim_id = await expense_claim(session, owner, 500)
    tx = await bank_row(session, owner, -500, date(2026, 8, 31))

    async with person(session, owner):
      r = await payout(session, owner, claim_id, tx)

    assert matches(r, {"ok": True, "voucher_number": 1})
    assert str(r["transaction_id"]) == str(tx)
    assert await tx_link(session, tx) == {"journal_entry_id": as_uuid(r["journal_entry_id"]), "link_basis": "user_confirmed", "link_evidence": None}
    assert matches(
      await balanced(session, r["journal_entry_id"]), {"status": "posted", "voucher_number": 1, "committed_actor_type": None, "debit": 500, "credit": 500}
    )

  @payout_pin
  async def test_an_mcp_connector_client_asserted_cron_system_derived_no_bank_row_nothing_linked(self, session: AsyncSession) -> None:
    owner = await payout_tenant(session)
    claims = [await expense_claim(session, owner, 100), await expense_claim(session, owner, 200), await expense_claim(session, owner, 300)]
    tx_mcp = await bank_row(session, owner, -100, date(2026, 8, 31))
    tx_cron = await bank_row(session, owner, -200, date(2026, 8, 31))

    mcp = await payout(session, owner, claims[0], tx_mcp, "mcp_oauth")
    cron = await payout(session, owner, claims[1], tx_cron, "cron")
    plain = await payout(session, owner, claims[2], None, "api_key")

    assert [mcp["ok"], cron["ok"], plain["ok"]] == [True, True, True]
    assert plain["transaction_id"] is None
    assert (await tx_link(session, tx_mcp))["link_basis"] == "client_asserted"
    assert (await tx_link(session, tx_cron))["link_basis"] == "system_derived"


# ---------------------------------------------------------------------------
# relink_stranded_transactions, create_document_version
# ---------------------------------------------------------------------------


async def stranded_pair(session: AsyncSession, owner: Seeded, amount: int, voucher_number: int) -> tuple[UUID, UUID]:
  """A posted verifikat with one 1930 line, and a stranded bank row of the same amount and date."""
  # Money out credits 1930, money in debits it: the line carries the row's sign.
  lines = (
    (Line("5010", debit_amount=-amount), Line("1930", credit_amount=-amount))
    if amount < 0
    else (Line("1930", debit_amount=amount), Line("3001", credit_amount=amount))
  )
  entry = await insert_posted_journal_entry(session, owner, entry_date=date(2026, 6, 1), voucher_number=voucher_number, source_type="import", lines=lines)
  row = await insert_transaction(session, owner.company_id, owner.user_id, amount=amount, transaction_date=date(2026, 6, 1))
  await session.execute(
    text("UPDATE transactions SET is_business = true, category = 'expense_office', reconciliation_method = 'manual' WHERE id = :t"), {"t": row}
  )
  return entry, row


RELINK_ACTOR = {"type": "user", "id": str(uuid4()), "label": "pg-real"}


class TestRelinkStrandedTransactions:
  @relink_pin
  async def test_rule_amount_date_with_rule_id_auto_exact_unique_whoever_starts_the_run_a_dry_run_writes_nothing(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    entry, row = await stranded_pair(session, owner, -250, 1001)

    await relink_stranded_transactions(session, owner.company_id, True, False, None, None)
    assert (await rows_of(session, "SELECT journal_entry_id, link_basis FROM transactions WHERE id = :t", t=row))[0] == {
      "journal_entry_id": None,
      "link_basis": None,
    }

    # A cron actor in the setting does not turn a rule into anything else.
    async with service(session, "cron"):
      await relink_stranded_transactions(session, owner.company_id, False, False, RELINK_ACTOR, None)
    linked = await rows_of(session, "SELECT journal_entry_id, reconciliation_method, link_basis, link_evidence FROM transactions WHERE id = :t", t=row)
    assert linked[0] == {
      "journal_entry_id": entry,
      "reconciliation_method": "auto_exact",
      "link_basis": "rule_amount_date",
      "link_evidence": {"rule_id": "auto_exact_unique"},
    }

  @relink_pin
  async def test_a_balanced_group_when_asked_rule_id_auto_exact_balanced_group_on_each_row(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    _, a = await stranded_pair(session, owner, 300, 2001)
    _, b = await stranded_pair(session, owner, 300, 2002)

    await relink_stranded_transactions(session, owner.company_id, False, True, RELINK_ACTOR, None)
    rows = await rows_of(session, "SELECT link_basis, link_evidence FROM transactions WHERE id = ANY(:ids) AND journal_entry_id IS NOT NULL", ids=[a, b])

    assert rows == [
      {"link_basis": "rule_amount_date", "link_evidence": {"rule_id": "auto_exact_balanced_group"}},
      {"link_basis": "rule_amount_date", "link_evidence": {"rule_id": "auto_exact_balanced_group"}},
    ]


async def linked_document(session: AsyncSession, owner: Seeded, link_basis: str | None, link_evidence: object | None, linked: bool) -> UUID:
  entry = await insert_posted_journal_entry(session, owner, voucher_number=1) if linked else None
  doc_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO document_attachments
        (id, user_id, company_id, file_name, mime_type, file_size_bytes, storage_path, sha256_hash,
         upload_source, journal_entry_id, link_basis, link_evidence)
      VALUES (:id, :u, :c, 'kvitto.pdf', 'application/pdf', 100, :path, repeat('a', 64), 'file_upload', :e, :b, CAST(:ev AS jsonb))
    """),
    {
      "id": doc_id,
      "u": owner.user_id,
      "c": owner.company_id,
      "path": f"documents/{owner.company_id}/{doc_id}.pdf",
      "e": entry,
      "b": link_basis,
      "ev": None if link_evidence is None else json.dumps(link_evidence),
    },
  )
  return doc_id


async def new_version(session: AsyncSession, owner: Seeded, doc_id: UUID) -> list[dict[str, Any]]:
  async with person(session, owner):
    new_id = await create_document_version(
      session, owner.user_id, doc_id, f"documents/{owner.company_id}/v2.pdf", "kvitto-v2.pdf", 2048, "application/pdf", "c" * 64
    )
  return await rows_of(
    session,
    "SELECT id, version, is_current_version, journal_entry_id, link_basis, link_evidence FROM document_attachments WHERE id = ANY(:ids) ORDER BY version",
    ids=[doc_id, as_uuid(new_id)],
  )


class TestCreateDocumentVersion:
  @document_version_pin
  async def test_the_new_version_of_an_underlag_on_a_posted_verifikat_keeps_its_basis_and_evidence(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    receipt = str(uuid4())
    doc = await linked_document(session, owner, "user_confirmed", {"receipt_id": receipt}, True)

    versions = await new_version(session, owner, doc)

    assert len(versions) == 2
    assert matches(versions[0], {"id": doc, "version": 1, "is_current_version": False, "link_basis": "user_confirmed"})
    assert matches(
      versions[1],
      {
        "version": 2,
        "is_current_version": True,
        "journal_entry_id": versions[0]["journal_entry_id"],
        "link_basis": "user_confirmed",
        "link_evidence": {"receipt_id": receipt},
      },
    )

  async def test_no_basis_recorded_on_the_old_version_none_on_the_new_one(self, session: AsyncSession) -> None:
    owner = await seed_company(session)
    doc = await linked_document(session, owner, None, None, False)

    versions = await new_version(session, owner, doc)

    assert matches(versions[1], {"version": 2, "journal_entry_id": None, "link_basis": None, "link_evidence": None})


class TestAGarbageActorChangesNothingTheBookingsDidBefore:
  @link_invoice_pin
  async def test_link_invoice_to_voucher_with_a_garbage_setting_or_a_garbage_actor_links_as_before_user_confirmed(self, session: AsyncSession) -> None:
    # No audited table and no actor CHECK on this path (a SEK invoice posts no kursdifferens verifikat), so the garbage
    # reaches only the helper, which keeps the door.
    owner = await seed_company(session)
    invoices = [await sek_customer_invoice(session, owner, 500), await sek_customer_invoice(session, owner, 700)]
    vouchers = [await paid_voucher(session, owner, 500, 11), await paid_voucher(session, owner, 700, 12)]

    async with person(session, owner):
      await actor_setting(session, "garbage")
      a = await link_invoice(session, owner, invoices[0], vouchers[0])
      await actor_setting(session, "")
      b = await link_invoice(session, owner, invoices[1], vouchers[1], "not-an-actor")
    rows = await rows_of(
      session, "SELECT invoice_id, amount, journal_entry_id, link_basis FROM invoice_payments WHERE invoice_id = ANY(:ids) ORDER BY amount", ids=invoices
    )

    assert matches(a, {"ok": True, "invoice_status": "paid", "payment_amount": 500})
    assert matches(b, {"ok": True, "invoice_status": "paid", "payment_amount": 700})
    assert rows == [
      {"invoice_id": invoices[0], "amount": 500, "journal_entry_id": vouchers[0], "link_basis": "user_confirmed"},
      {"invoice_id": invoices[1], "amount": 700, "journal_entry_id": vouchers[1], "link_basis": "user_confirmed"},
    ]

  async def test_match_batch_allocate_and_create_expense_payout_batch_a_garbage_actor_is_refused_by_the_actor_checks(self, session: AsyncSession) -> None:
    # Both post a verifikat. A garbage actor setting fails the audit row of that verifikat (audit_log_actor_type_check)
    # and a garbage passed actor fails committed_actor_type: refusals that predate the link basis and come before any
    # link is written.
    owner = await payout_tenant(session)
    # The engine's port backfills a missing BAS account before it posts, and that chart insert would meet the garbage
    # actor first (fail-open, then AccountsNotInChartError); with 2440 in the chart the verifikat is the first write.
    await session.execute(
      text("""
        INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
        VALUES (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit', true) ON CONFLICT DO NOTHING
      """),
      {"u": owner.user_id, "c": owner.company_id},
    )
    si = await sek_supplier_invoice(session, owner, 400)
    tx = await bank_row(session, owner, -400)
    claim_id = await expense_claim(session, owner, 250)
    payout_tx = await bank_row(session, owner, -250, date(2026, 8, 31))
    allocations = [{"kind": "supplier_invoice", "supplier_invoice_id": str(si), "amount": 400}]

    async def attempt(call: Any, actor_type: str | None, setting: str) -> str | None:
      try:
        async with session.begin_nested():
          await actor_setting(session, setting)
          await with_actor(actor_type, None, call)
      except (DBAPIError, BookkeepingDatabaseError) as err:
        return str(err)
      return None

    def mba() -> Any:
      return match_batch_allocate(session, tx, allocations, owner.company_id)

    def payout_call() -> Any:
      return create_expense_payout_batch(session, owner.company_id, [str(claim_id)], "2026-08-31", "1930", transaction_id=str(payout_tx))

    async with person(session, owner):
      errors = {
        "mba_setting": await attempt(mba, None, "garbage"),
        "mba_param": await attempt(mba, "not-an-actor", ""),
        "payout_setting": await attempt(payout_call, None, "garbage"),
        "payout_param": await attempt(payout_call, "not-an-actor", ""),
      }
    linked = await rows_of(session, "SELECT count(*)::int AS n FROM transactions WHERE id = ANY(:ids) AND journal_entry_id IS NOT NULL", ids=[tx, payout_tx])

    assert errors["mba_setting"] is not None and "audit_log_actor_type_check" in errors["mba_setting"]
    assert errors["mba_param"] is not None and "actor_type_check" in errors["mba_param"]
    assert errors["payout_setting"] is not None and "audit_log_actor_type_check" in errors["payout_setting"]
    assert errors["payout_param"] is not None and "actor_type_check" in errors["payout_param"]
    assert linked[0]["n"] == 0
