# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The SQL functions revision 0008_platform_schema_03 keeps, and the three Python ports whose SQL changed at the pin.

The chunk's trigger functions (guards, append-only trails, audit triggers, derived state) stay in SQL with the helpers
they call. Their triggers are platform.schema.06's rows, so each case attaches the head trigger
(docs/port/schema/accounted_public_schema.sql) inside the test's transaction when the database does not have it yet,
as test_pg_schema_02_functions does. The nine replaced functions are exercised on their existing triggers.
"""

import re
from datetime import date
from functools import cache
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from api.cash_accounts.configuration import bank_configuration_token
from api.cash_accounts.psd2 import niban
from api.invoices import completion_work as queue
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  commit_checks,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_document,
  insert_draft_journal_entry,
  insert_lines,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  post,
  refused,
  scalar,
  seed_company,
)
from api.transactions.bank_booking_state import capture_bank_booking_context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAID_OUT = (Line("5410", debit_amount=100), Line("1930", credit_amount=100))

HEAD_SCHEMA = Path(__file__).resolve().parents[6] / "docs/port/schema/accounted_public_schema.sql"


@cache
def head_trigger(table: str, name: str) -> str:
  m = re.search(rf"^CREATE (?:CONSTRAINT )?TRIGGER {name} .* ON public\.{table} .*;$", HEAD_SCHEMA.read_text(), re.M)
  assert m, f"{table}.{name} is not in the head schema"
  return m.group(0)


async def attach(session: AsyncSession, table: str, *names: str) -> None:
  """The head triggers on `table`, created for this transaction unless platform.schema.06 already did."""
  for name in names:
    exists = await scalar(session, "SELECT count(*) FROM pg_trigger WHERE tgrelid = to_regclass(:t) AND tgname = :n", t=f"public.{table}", n=name)
    if not exists:
      await session.execute(text(head_trigger(table, name)))


async def run(session: AsyncSession, sql: str, **params: object) -> None:
  await session.execute(text(sql), params)


async def booking_context(session: AsyncSession, s: Seeded, transaction_id: UUID) -> list[dict]:
  """The bank_booking_context snapshot application posting writes for one bank row (as insert_posted_bank_journal_entry)."""
  sql = (
    "SELECT t.id AS transaction_id, t.cash_account_id, t.date::text AS date, t.amount::float8 AS amount, COALESCE(t.currency, 'SEK') AS currency, "
    + "public.bank_anchor_settlement_account(t.company_id, t.cash_account_id, t.currency) AS settlement_account "
    + "FROM transactions t WHERE t.id = :t AND t.company_id = :c"
  )
  row = (await session.execute(text(sql), {"t": transaction_id, "c": s.company_id})).mappings().one()
  return [dict(row)]


async def insert_card_account(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO cash_accounts (company_id, ledger_account, currency, kind, source, enabled) VALUES (:c, '2890', 'SEK', 'card', 'manual', true) RETURNING id",
    c=s.company_id,
  )


async def sandbox(session: AsyncSession, s: Seeded) -> None:
  await run(
    session, "INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)", c=s.company_id, u=s.user_id
  )
  await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")


async def insert_customer(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO customers (user_id, company_id, name, customer_type, country) VALUES (:u, :c, 'Kund AB', 'swedish_business', 'SE') RETURNING id",
    u=s.user_id,
    c=s.company_id,
  )


async def insert_invoice(
  session: AsyncSession,
  s: Seeded,
  customer_id: UUID,
  *,
  status: str = "sent",
  total: int = 1000,
  credited_invoice_id: UUID | None = None,
  document_type: str = "invoice",
) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, status, currency,
                          subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, credited_invoice_id)
    VALUES (:u, :c, :cust, :n, :dt, '2026-06-01', '2026-07-01', :st, 'SEK', :tot, 0, :tot, 0, :remaining, 'standard_25', :cr)
    RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    cust=customer_id,
    n=f"F-{uuid4().hex[:10]}",
    dt=document_type,
    st=status,
    tot=total,
    remaining=abs(total),
    cr=credited_invoice_id,
  )


async def insert_payment(session: AsyncSession, s: Seeded, invoice_id: UUID, *, source: str = "manual", amount: int = 400) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source)
    VALUES (:u, :c, :i, '2026-06-10', :a, 'SEK', :src) RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
    i=invoice_id,
    a=amount,
    src=source,
  )


async def insert_connection(session: AsyncSession, s: Seeded, *, state: str = "active") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO collection_connections (company_id, route, provider_ref, display_name, catalogue_terms_version, consented_by, consented_at,
                                        state, sub_status)
    VALUES (:c, 'fake', 'prov-1', 'Inkasso', 'v1', :u, now(), :st, NULL) RETURNING id
    """,
    c=s.company_id,
    u=s.user_id,
    st=state,
  )


async def insert_case(session: AsyncSession, s: Seeded, invoice_id: UUID, connection_id: UUID, *, submission_status: str = "submitted") -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO collection_cases (company_id, invoice_id, connection_id, origin, start_step, claim_amount, bank_check, submission_status)
    VALUES (:c, :i, :cn, 'handover', 'reminder', 1000, '{}'::jsonb, :ss) RETURNING id
    """,
    c=s.company_id,
    i=invoice_id,
    cn=connection_id,
    ss=submission_status,
  )


class Collections:
  def __init__(self, s: Seeded, customer_id: UUID, invoice_id: UUID, connection_id: UUID, case_id: UUID) -> None:
    self.s, self.customer_id, self.invoice_id, self.connection_id, self.case_id = s, customer_id, invoice_id, connection_id, case_id


async def collections(session: AsyncSession) -> Collections:
  """A company with a sent invoice handed over on an active connection (the case submitted to the provider)."""
  s = await seed_company(session)
  customer_id = await insert_customer(session, s)
  invoice_id = await insert_invoice(session, s, customer_id)
  connection_id = await insert_connection(session, s)
  await attach(session, "collection_cases", "collection_case_invoice_guard")
  case_id = await insert_case(session, s, invoice_id, connection_id)
  return Collections(s, customer_id, invoice_id, connection_id, case_id)


KEPT = [
  "audit_employee_pay_basis",
  "audit_service_accounts",
  "audit_sie_completed_chunk",
  "autogiro_mandates_refresh_drafts",
  "bank_anchor_settlement_account",
  "bank_row_posted_anchor",
  "bank_session_namespace",
  "beneficial_owner_assessments_append_only",
  "block_cancel_invoice_with_open_collection_case",
  "block_delete_collected_payment",
  "block_document_deletion",
  "block_invoice_attachment_document_deletion",
  "block_transaction_link_to_opening_balance",
  "block_voucher_link_to_non_bank_movement",
  "booking_review_rules_immutable",
  "business_event_entries_guard",
  "business_events_append_only",
  "byra_task_clients",
  "byra_task_clients_for",
  "byra_task_completions_guard",
  "byra_task_rules_guard",
  "cancel_open_payment_orders_for_closed_invoice",
  "capital_changes_guard",
  "cash_account_observation_keys",
  "cash_account_payee_json",
  "cash_accounts_payee_iban_follows_identity",
  "cash_forecast_rows_same_company",
  "cash_transaction_is_movable",
  "categorization_templates_bump_version",
  "check_bank_split_balance",
  "cleanup_sandbox_user",
  "collection_case_event_company_guard",
  "collection_case_events_immutable",
  "collection_case_invoice_guard",
  "collection_collected_payment_shape_guard",
  "collection_connection_events_immutable",
  "collection_forward_case_failed",
  "collection_forward_case_for_invoice",
  "collection_forward_credit_note",
  "collection_forward_credit_note_deleted",
  "collection_forward_payment_deleted",
  "collection_forward_payment_inserted",
  "collection_payment_forward_shape_guard",
  "collection_settlement_line_shape_guard",
  "collection_settlement_shape_guard",
  "collection_sweep_hit_shape_guard",
  "companies_byra_client_number_follows_team",
  "company_grants_immutable",
  "company_inboxes_previous_follow_active",
  "company_roles_guard",
  "company_signatory_rules_guard",
  "corporate_decisions_guard",
  "corporate_meetings_guard",
  "counterparty_setoffs_guard",
  "dividend_distributions_guard",
  "dividends_guard",
  "enforce_asset_opening_after_depreciation",
  "enforce_asset_post_disposal_immutability",
  "invoice_attachments_fixed",
  "normalize_iban",
  "posted_entries_naming_bank_row",
  "service_request_actor",
  "standing_correction",
]
MOVED_TO_PYTHON = [
  "backfill_agent_identities",
  "bank_account_candidate_entries",
  "bank_account_candidate_lines",
  "bank_account_unlinked_entries",
  "bank_account_unlinked_lines",
  "bank_configuration_token",
  "book_counterparty_setoff",
  "booking_review_entry_matches",
  "booking_review_entry_parties",
  "booking_review_vat_classes",
  "build_ledger_tagset_days",
  "capture_bank_booking_context",
  "cash_account_refusal_detail",
  "categorize_operation_pattern",
  "check_asset_component_split",
  "claim_invoice_completion_work",
  "commit_accrual_dissolution",
  "commit_accrual_installment",
  "commit_provider_migration_source_rate_links",
  "compact_ledger_tagset_days",
  "customer_merge_preview",
  "delete_empty_fiscal_period",
  "delete_empty_fiscal_period_preview",
  "dimension_code_trim",
  "dimension_tag_code",
  "document_clearing_sek",
]


class TestTheChunksFunctions:
  @pytest.mark.parametrize("name", KEPT)
  async def test_is_kept_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 1

  @pytest.mark.parametrize("name", MOVED_TO_PYTHON)
  async def test_is_not_created_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 0


class TestHelpers:
  @pytest.mark.parametrize(("raw", "normalized"), [(" se45 5000 0000 0583 9825 7466 ", "SE4550000000058398257466"), ("  ", None), (None, None)])
  async def test_normalize_iban(self, session: AsyncSession, raw: str | None, normalized: str | None) -> None:
    assert await scalar(session, "SELECT public.normalize_iban(:r)", r=raw) == normalized

  @pytest.mark.parametrize(
    ("raw", "normalized"), [("se00\u00a00000", "SE00\u00a00000"), ("\u00a0", "\u00a0"), ("se00\u20090000", "SE000000"), ("\u2009", None)]
  )
  async def test_niban_is_normalize_iban(self, session: AsyncSession, raw: str, normalized: str | None) -> None:
    assert niban(raw) == normalized
    assert await scalar(session, "SELECT public.normalize_iban(:r)", r=raw) == normalized

  async def test_niban_strips_the_characters_normalize_iban_strips(self, session: AsyncSession) -> None:
    spaces = [chr(i) for i in range(1, 0x10000) if chr(i).isspace() or chr(i) in "\u200b\u2060\ufeff"]
    stripped = await scalar(
      session, "SELECT array_agg(c ORDER BY n) FROM unnest(CAST(:s AS text[])) WITH ORDINALITY AS t(c, n) WHERE public.normalize_iban(c) IS NULL", s=spaces
    )
    assert [c for c in spaces if niban(c) is None] == stripped

  async def test_bank_session_namespace(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT public.bank_session_namespace('open_payments')") == "openpayments"
    assert await scalar(session, "SELECT public.bank_session_namespace('enable_banking')") == "enablebanking"
    assert await scalar(session, "SELECT public.bank_session_namespace(NULL)") == "enablebanking"

  async def test_cash_account_observation_keys(self, session: AsyncSession) -> None:
    keys = await scalar(session, "SELECT public.cash_account_observation_keys()")
    assert keys == ["balance", "available_balance", "balance_updated_at", "balance_reference", "updated_at"]

  async def test_service_request_actor_names_nobody_without_the_service_role(self, session: AsyncSession) -> None:
    await run(
      session,
      "SELECT set_config('request.headers', :h, true)",
      h='{"x-accounted-actor": "{\\"user_id\\": \\"' + str(uuid4()) + '\\", \\"type\\": \\"cron\\"}"}',
    )
    row = (await session.execute(text("SELECT user_id, actor_type, actor_label FROM public.service_request_actor()"))).one()
    assert tuple(row) == (None, None, None)

  async def test_invoice_attachments_fixed_once_issued_or_sent(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    draft = await insert_invoice(session, s, customer_id, status="draft")
    sent = await insert_invoice(session, s, customer_id)
    assert await scalar(session, "SELECT public.invoice_attachments_fixed(:i)", i=draft) is False
    assert await scalar(session, "SELECT public.invoice_attachments_fixed(:i)", i=sent) is True

  async def test_posted_entries_naming_bank_row_reads_the_source_and_the_booking_context(self, session: AsyncSession) -> None:
    # One bank row per booking: guard_bank_row_single_booking refuses a second posted verifikat naming a booked row.
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    tx2 = await insert_transaction(session, s.company_id, s.user_id)
    other = await insert_transaction(session, s.company_id, s.user_id)
    by_context = await insert_posted_journal_entry(session, s, voucher_number=2, lines=PAID_OUT, bank_booking_context=await booking_context(session, s, tx))
    by_source = await insert_posted_bank_journal_entry(session, s, transaction_id=tx2, voucher_number=1, lines=PAID_OUT)
    await insert_draft_journal_entry(session, s, source_type="bank_transaction", source_id=other)
    rows = (await session.execute(text("SELECT * FROM public.posted_entries_naming_bank_row(:c, :t)"), {"c": s.company_id, "t": tx})).scalars().all()
    assert rows == [by_context]
    rows = (await session.execute(text("SELECT * FROM public.posted_entries_naming_bank_row(:c, :t)"), {"c": s.company_id, "t": tx2})).scalars().all()
    assert set(rows) == {by_source}
    assert (await session.execute(text("SELECT * FROM public.posted_entries_naming_bank_row(:c, :t)"), {"c": s.company_id, "t": other})).all() == []
    elsewhere = await seed_company(session)
    assert (await session.execute(text("SELECT * FROM public.posted_entries_naming_bank_row(:c, :t)"), {"c": elsewhere.company_id, "t": tx})).all() == []

  async def test_bank_row_posted_anchor_reads_the_pointer_and_the_links(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    linked_tx = await insert_transaction(session, s.company_id, s.user_id)
    linked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await run(
      session,
      "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role) VALUES (:u, :c, :t, :e, -100, :r)",
      u=s.user_id,
      c=s.company_id,
      t=linked_tx,
      e=linked,
      r="bank_line",
    )
    anchor = "SELECT public.bank_row_posted_anchor(:c, :t, NULL)"
    assert await scalar(session, anchor, c=s.company_id, t=linked_tx) == linked
    pointed_tx = await insert_transaction(session, s.company_id, s.user_id)
    pointed = await insert_posted_journal_entry(session, s, voucher_number=2, lines=PAID_OUT)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=pointed, t=pointed_tx)
    assert await scalar(session, anchor, c=s.company_id, t=pointed_tx) == pointed
    clearing_tx = await insert_transaction(session, s.company_id, s.user_id)
    await run(
      session,
      "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role) VALUES (:u, :c, :t, :e, -100, 'clearing')",
      u=s.user_id,
      c=s.company_id,
      t=clearing_tx,
      e=await insert_posted_journal_entry(session, s, voucher_number=3, lines=PAID_OUT),
    )
    assert await scalar(session, anchor, c=s.company_id, t=clearing_tx) is None
    assert await scalar(session, anchor, c=uuid4(), t=linked_tx) is None

  async def test_byra_task_clients_are_the_byra_teams_clients_the_member_can_write(self, session: AsyncSession) -> None:
    byra = await byra_team(session)
    rows = (await session.execute(text("SELECT team_id, company_id FROM public.byra_task_clients_for(:u, true)"), {"u": byra.member})).all()
    assert [tuple(r) for r in rows] == [(byra.team_id, byra.client)]
    assert (await session.execute(text("SELECT * FROM public.byra_task_clients_for(:u, true)"), {"u": byra.viewer})).all() == []
    assert len((await session.execute(text("SELECT * FROM public.byra_task_clients_for(:u, false)"), {"u": byra.viewer})).all()) == 1
    async with as_user(session, byra.member):
      assert len((await session.execute(text("SELECT * FROM public.byra_task_clients(true)"))).all()) == 1
    assert (await session.execute(text("SELECT * FROM public.byra_task_clients(true)"))).all() == []


class TestCollectionCases:
  async def test_a_case_is_opened_only_on_an_owed_invoice_over_an_active_connection(self, session: AsyncSession) -> None:
    c = await collections(session)
    draft = await insert_invoice(session, c.s, c.customer_id, status="draft")
    async with refused(session, "the invoice is not issued and owed"):
      await insert_case(session, c.s, draft, c.connection_id)
    credit = await insert_invoice(session, c.s, c.customer_id, total=-200, credited_invoice_id=c.invoice_id)
    async with refused(session, "only the company's own customer invoices"):
      await insert_case(session, c.s, credit, c.connection_id)
    other = await seed_company(session)
    idle = await insert_connection(session, other, state="needs_setup")
    unhanded = await insert_invoice(session, other, await insert_customer(session, other))
    async with refused(session, "COLLECTION_CASE_CONNECTION_INVALID"):
      await insert_case(session, other, unhanded, idle)
    async with refused(session, "COLLECTION_CASE_CONNECTION_INVALID"):
      await insert_case(session, other, unhanded, c.connection_id)
    owed = await insert_invoice(session, c.s, c.customer_id)
    async with refused(session, "the invoice does not belong to the company"):
      await insert_case(session, other, owed, c.connection_id)
    await insert_case(session, c.s, owed, c.connection_id)
    async with refused(session, "keeps its company, invoice and connection"):
      await run(session, "UPDATE collection_cases SET invoice_id = :i WHERE id = :k", i=owed, k=c.case_id)

  async def test_an_invoice_with_an_open_case_is_not_cancelled(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoices", "block_cancel_invoice_with_open_collection_case")
    async with refused(session, "COLLECTION_CASE_OPEN"):
      await run(session, "UPDATE invoices SET status = 'cancelled' WHERE id = :i", i=c.invoice_id)
    other = await insert_invoice(session, c.s, c.customer_id)
    await run(session, "UPDATE invoices SET status = 'cancelled' WHERE id = :i", i=other)

  async def test_case_events_belong_to_the_case_company_and_never_change(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "collection_case_events", "collection_case_event_company_guard", "collection_case_events_immutable")
    insert = "INSERT INTO collection_case_events (company_id, case_id, occurred_at, kind, label) VALUES (:c, :k, now(), 'note', 'Brev') RETURNING id"
    other = await seed_company(session)
    async with refused(session, "belongs to its case's company"):
      await scalar(session, insert, c=other.company_id, k=c.case_id)
    event = await scalar(session, insert, c=c.s.company_id, k=c.case_id)
    async with refused(session, "collection_case_events is append-only"):
      await run(session, "UPDATE collection_case_events SET label = 'x' WHERE id = :e", e=event)
    async with refused(session, "collection_case_events is append-only"):
      await run(session, "DELETE FROM collection_case_events WHERE id = :e", e=event)
    await sandbox(session, c.s)
    assert (await session.execute(text("DELETE FROM collection_case_events WHERE id = :e"), {"e": event})).rowcount == 1

  async def test_connection_events_never_change(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "collection_connection_events", "collection_connection_events_immutable")
    event = await scalar(
      session,
      "INSERT INTO collection_connection_events (company_id, connection_id, to_state) VALUES (:c, :n, 'active') RETURNING id",
      c=c.s.company_id,
      n=c.connection_id,
    )
    async with refused(session, "collection_connection_events is append-only"):
      await run(session, "UPDATE collection_connection_events SET to_state = 'disconnected' WHERE id = :e", e=event)
    async with refused(session, "collection_connection_events is append-only"):
      await run(session, "DELETE FROM collection_connection_events WHERE id = :e", e=event)
    await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")
    async with refused(session, "collection_connection_events is append-only"):
      await run(session, "DELETE FROM collection_connection_events WHERE id = :e", e=event)

  async def test_collected_payments_sweep_hits_and_settlements_keep_their_shape(self, session: AsyncSession) -> None:
    c = await collections(session)
    other_invoice = await insert_invoice(session, c.s, c.customer_id)
    await attach(session, "collection_collected_payments", "collection_collected_payment_shape_guard")
    collected = (
      "INSERT INTO collection_collected_payments (company_id, case_id, invoice_id, provider_payment_ref, paid_at, capital_paid) "
      + "VALUES (:c, :k, :i, :r, '2026-06-20', 100) RETURNING id"
    )
    async with refused(session, "same company and invoice"):
      await scalar(session, collected, c=c.s.company_id, k=c.case_id, i=other_invoice, r="p-0")
    payment = await scalar(session, collected, c=c.s.company_id, k=c.case_id, i=c.invoice_id, r="p-1")
    async with refused(session, "keeps its company, case, invoice and provider reference"):
      await run(session, "UPDATE collection_collected_payments SET provider_payment_ref = 'p-2' WHERE id = :p", p=payment)

    tx = await insert_transaction(session, c.s.company_id, c.s.user_id, amount=100)
    await attach(session, "collection_sweep_hits", "collection_sweep_hit_shape_guard")
    other = await seed_company(session)
    hit = "INSERT INTO collection_sweep_hits (company_id, case_id, transaction_id, reason, amount, transaction_date) VALUES (:c, :k, :t, 'name', 100, '2026-06-20') RETURNING id"
    async with refused(session, "belongs to its case's company"):
      await scalar(session, hit, c=other.company_id, k=c.case_id, t=tx)
    hit_id = await scalar(session, hit, c=c.s.company_id, k=c.case_id, t=tx)
    async with refused(session, "keeps its company, case and bank row"):
      await run(
        session,
        "UPDATE collection_sweep_hits SET transaction_id = :t WHERE id = :h",
        t=await insert_transaction(session, c.s.company_id, c.s.user_id),
        h=hit_id,
      )

    await attach(session, "collection_settlements", "collection_settlement_shape_guard")
    await attach(session, "collection_settlement_lines", "collection_settlement_line_shape_guard")
    settlement = (
      "INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok) "
      + "VALUES (:c, :n, :r, '2026-06-30', 100, 'SEK', true) RETURNING id"
    )
    async with refused(session, "a collections connection of the same company"):
      await scalar(session, settlement, c=other.company_id, n=c.connection_id, r="s-0")
    settlement_id = await scalar(session, settlement, c=c.s.company_id, n=c.connection_id, r="s-1")
    async with refused(session, "keeps its company, connection, reference, amount, date and currency"):
      await run(session, "UPDATE collection_settlements SET amount = 200 WHERE id = :s", s=settlement_id)
    line = (
      "INSERT INTO collection_settlement_lines (company_id, settlement_id, position, kind, in_payout, recipient, amount, provider_type, case_id, invoice_id) "
      + "VALUES (:c, :s, :p, 'principal', true, 'creditor', 100, 'Capital', :k, :i) RETURNING id"
    )
    async with refused(session, "a settlement of the same company"):
      await scalar(session, line, c=other.company_id, s=settlement_id, p=0, k=None, i=None)
    other_case = await insert_case(
      session, other, await insert_invoice(session, other, await insert_customer(session, other)), await insert_connection(session, other)
    )
    async with refused(session, "only name a case of the same company"):
      await scalar(session, line, c=c.s.company_id, s=settlement_id, p=0, k=other_case, i=None)
    line_id = await scalar(session, line, c=c.s.company_id, s=settlement_id, p=0, k=c.case_id, i=c.invoice_id)
    async with refused(session, "keeps its settlement, position, kind and amounts"):
      await run(session, "UPDATE collection_settlement_lines SET amount = 50 WHERE id = :l", l=line_id)


class TestCollectionPaymentForwards:
  async def forwards(self, session: AsyncSession, case_id: UUID) -> list[tuple]:
    rows = await session.execute(
      text("SELECT kind, amount, status, last_error FROM collection_payment_forwards WHERE case_id = :k ORDER BY created_at, kind"), {"k": case_id}
    )
    return [tuple(r) for r in rows]

  async def test_a_forward_names_its_case_and_a_credit_note_of_the_case_invoice(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "collection_payment_forwards", "collection_payment_forward_shape_guard")
    payment = await insert_payment(session, c.s, c.invoice_id)
    forward = (
      "INSERT INTO collection_payment_forwards (company_id, case_id, kind, invoice_payment_id, credit_invoice_id, amount, payment_date) "
      + "VALUES (:c, :k, :kind, :p, :cn, 100, '2026-06-20') RETURNING id"
    )
    other = await seed_company(session)
    async with refused(session, "belongs to its case's company"):
      await scalar(session, forward, c=other.company_id, k=c.case_id, kind="payment", p=payment, cn=None)
    unrelated = await insert_invoice(session, c.s, c.customer_id, total=-100, credited_invoice_id=await insert_invoice(session, c.s, c.customer_id))
    async with refused(session, "credits the case's invoice"):
      await scalar(session, forward, c=c.s.company_id, k=c.case_id, kind="credit_note", p=None, cn=unrelated)
    # collection_forward_payment_inserted forwarded the payment when it was recorded.
    forward_id = await scalar(session, "SELECT id FROM collection_payment_forwards WHERE case_id = :k AND invoice_payment_id = :p", k=c.case_id, p=payment)
    await run(session, "UPDATE collection_payment_forwards SET attempts = 1 WHERE id = :f", f=forward_id)
    async with refused(session, "keeps its company, case and subject"):
      await run(
        session,
        "UPDATE collection_payment_forwards SET invoice_payment_id = :p WHERE id = :f",
        p=await insert_payment(session, c.s, c.invoice_id),
        f=forward_id,
      )

  async def test_a_payment_on_a_handed_over_invoice_is_forwarded_and_its_removal_reverted(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoice_payments", "collection_forward_payment_inserted", "collection_forward_payment_deleted", "block_delete_collected_payment")
    paid = await insert_payment(session, c.s, c.invoice_id, amount=400)
    await insert_payment(session, c.s, c.invoice_id, source="collections", amount=100)
    assert await self.forwards(session, c.case_id) == [("payment", 400, "pending", None)]
    await run(session, "DELETE FROM invoice_payments WHERE id = :p", p=paid)
    assert await self.forwards(session, c.case_id) == [("payment", 400, "skipped", "payment_removed")]

    forwarded = await insert_payment(session, c.s, c.invoice_id, amount=300)
    await run(session, "UPDATE collection_payment_forwards SET status = 'forwarded', forwarded_at = now() WHERE invoice_payment_id = :p", p=forwarded)
    await run(session, "DELETE FROM invoice_payments WHERE id = :p", p=forwarded)
    assert (await self.forwards(session, c.case_id))[-1] == ("payment", 300, "revert_pending", None)

  async def test_a_payment_after_the_case_closed_paid_is_still_forwarded(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoice_payments", "collection_forward_payment_inserted")
    await run(
      session, "UPDATE collection_cases SET is_open = false, closed_at = now(), close_reason = 'paid', stage = 'closed_paid' WHERE id = :k", k=c.case_id
    )
    await insert_payment(session, c.s, c.invoice_id, amount=50)
    assert await self.forwards(session, c.case_id) == [("payment", 50, "pending", None)]
    assert await scalar(session, "SELECT public.collection_forward_case_for_invoice(:c, :i, false)", c=c.s.company_id, i=c.invoice_id) is None

  async def test_an_unsubmitted_case_forwards_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice_id = await insert_invoice(session, s, await insert_customer(session, s))
    case_id = await insert_case(session, s, invoice_id, await insert_connection(session, s), submission_status="preparing")
    await attach(session, "invoice_payments", "collection_forward_payment_inserted")
    await insert_payment(session, s, invoice_id)
    assert await self.forwards(session, case_id) == []

  async def test_an_issued_credit_note_is_forwarded_and_withdrawn_when_it_goes_back_to_draft(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoices", "collection_forward_credit_note", "collection_forward_credit_note_deleted")
    credit = await insert_invoice(session, c.s, c.customer_id, total=-250, credited_invoice_id=c.invoice_id)
    assert await self.forwards(session, c.case_id) == [("credit_note", 250, "pending", None)]
    await run(session, "UPDATE invoices SET status = 'draft' WHERE id = :i", i=credit)
    assert await self.forwards(session, c.case_id) == [("credit_note", 250, "skipped", "credit_note_withdrawn")]
    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :i", i=credit)
    assert await self.forwards(session, c.case_id) == [("credit_note", 250, "pending", None)]
    await run(session, "DELETE FROM invoices WHERE id = :i", i=credit)
    assert await self.forwards(session, c.case_id) == [("credit_note", 250, "skipped", "credit_note_removed")]

  async def test_a_failed_submission_skips_the_pending_forwards(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoice_payments", "collection_forward_payment_inserted")
    await attach(session, "collection_cases", "collection_forward_case_failed")
    await insert_payment(session, c.s, c.invoice_id)
    await run(session, "UPDATE collection_cases SET submission_status = 'failed', is_open = false, closed_at = now() WHERE id = :k", k=c.case_id)
    assert await self.forwards(session, c.case_id) == [("payment", 400, "skipped", "case_submission_failed")]


class TestCollectedPaymentDeletion:
  async def test_a_collected_payment_is_rebooked_not_deleted(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoice_payments", "block_delete_collected_payment")
    manual = await insert_payment(session, c.s, c.invoice_id)
    collected = await insert_payment(session, c.s, c.invoice_id, source="collections")
    assert (await session.execute(text("DELETE FROM invoice_payments WHERE id = :p"), {"p": manual})).rowcount == 1
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await run(session, "DELETE FROM invoice_payments WHERE id = :p", p=collected)
    await run(session, "SELECT set_config('gnubok.collections_rebook', 'true', true)")
    assert (await session.execute(text("DELETE FROM invoice_payments WHERE id = :p"), {"p": collected})).rowcount == 1

  async def test_the_sandbox_teardown_removes_it(self, session: AsyncSession) -> None:
    c = await collections(session)
    await attach(session, "invoice_payments", "block_delete_collected_payment")
    collected = await insert_payment(session, c.s, c.invoice_id, source="collections")
    await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")
    async with refused(session, "COLLECTED_PAYMENT_DELETE_BLOCKED"):
      await run(session, "DELETE FROM invoice_payments WHERE id = :p", p=collected)
    await sandbox(session, c.s)
    assert (await session.execute(text("DELETE FROM invoice_payments WHERE id = :p"), {"p": collected})).rowcount == 1


class TestBusinessEvents:
  async def test_an_event_links_only_to_a_draft_verifikat_of_its_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "business_events", "business_events_append_only")
    await attach(session, "business_event_entries", "business_event_entries_guard", "business_event_entries_append_only")
    event = await scalar(
      session,
      "INSERT INTO business_events (id, company_id, kind, occurred_on) VALUES (gen_random_uuid(), :c, 'invoice.issued', '2026-06-01') RETURNING id",
      c=s.company_id,
    )
    link = "INSERT INTO business_event_entries (business_event_id, journal_entry_id, company_id) VALUES (:b, :e, :c)"
    posted = await insert_posted_journal_entry(session, s, voucher_number=1)
    async with refused(session, "BUSINESS_EVENT_LINK_NOT_DRAFT"):
      await run(session, link, b=event, e=posted, c=s.company_id)
    other = await seed_company(session)
    elsewhere = await insert_draft_journal_entry(session, other)
    async with refused(session, "journal entry .* does not belong to company"):
      await run(session, link, b=event, e=elsewhere, c=s.company_id)
    async with refused(session, "business event .* does not belong to company"):
      await run(session, link, b=event, e=elsewhere, c=other.company_id)
    draft = await insert_draft_journal_entry(session, s)
    await run(session, link, b=event, e=draft, c=s.company_id)
    async with refused(session, "business_event_entries is append-only: UPDATE"):
      await run(session, "UPDATE business_event_entries SET role = 'correction' WHERE business_event_id = :b", b=event)
    async with refused(session, "business_events is append-only: UPDATE"):
      await run(session, "UPDATE business_events SET occurred_on = '2026-06-02' WHERE id = :b", b=event)
    async with refused(session, "business_events is append-only: DELETE"):
      await run(session, "DELETE FROM business_events WHERE id = :b", b=event)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM business_events WHERE id = :b"), {"b": event})).rowcount == 1


async def insert_party(session: AsyncSession, s: Seeded, name: str = "Anna Andersson") -> UUID:
  return await scalar(session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, :n) RETURNING id", c=s.company_id, u=s.user_id, n=name)


class TestCorporateRegister:
  async def test_roles_and_signatory_rules_are_end_dated_once(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "company_roles", "company_roles_guard")
    await attach(session, "company_signatory_rules", "company_signatory_rules_guard")
    role = await scalar(
      session,
      "INSERT INTO company_roles (company_id, party_id, role, source, valid_from) VALUES (:c, :p, 'vd', 'person', '2026-01-01') RETURNING id",
      c=s.company_id,
      p=await insert_party(session, s),
    )
    async with refused(session, "only the end date, registration date and details"):
      await run(session, "UPDATE company_roles SET role = 'vice_vd' WHERE id = :r", r=role)
    await run(session, "UPDATE company_roles SET valid_to = '2026-06-30' WHERE id = :r", r=role)
    async with refused(session, "COMPANY_ROLE_ALREADY_ENDED"):
      await run(session, "UPDATE company_roles SET valid_to = '2026-07-31' WHERE id = :r", r=role)
    async with refused(session, "a role is end-dated, never deleted"):
      await run(session, "DELETE FROM company_roles WHERE id = :r", r=role)

    rule = await scalar(
      session, "INSERT INTO company_signatory_rules (company_id, rule_text, source) VALUES (:c, 'Styrelsen', 'person') RETURNING id", c=s.company_id
    )
    async with refused(session, "only the end date and registration date of a signatory rule"):
      await run(session, "UPDATE company_signatory_rules SET rule_text = 'VD' WHERE id = :r", r=rule)
    await run(session, "UPDATE company_signatory_rules SET valid_to = '2026-06-30' WHERE id = :r", r=rule)
    async with refused(session, "the signatory rule has already ended"):
      await run(session, "UPDATE company_signatory_rules SET valid_to = NULL WHERE id = :r", r=rule)
    async with refused(session, "a signatory rule is end-dated, never deleted"):
      await run(session, "DELETE FROM company_signatory_rules WHERE id = :r", r=rule)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM company_signatory_rules WHERE id = :r"), {"r": rule})).rowcount == 1

  async def test_board_meetings_are_numbered_when_held_and_signed_minutes_are_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "corporate_meetings", "corporate_meetings_guard")
    await attach(session, "corporate_decisions", "corporate_decisions_guard")
    meeting = "INSERT INTO corporate_meetings (company_id, kind, organ, meeting_date, status, held_at) VALUES (:c, 'styrelsemote', 'styrelse', :d, :st, :h) RETURNING id"
    async with refused(session, "a meeting starts as an unnumbered draft"):
      await scalar(session, meeting, c=s.company_id, d=date(2026, 3, 1), st="held", h=date(2026, 3, 1))
    first = await scalar(session, meeting, c=s.company_id, d=date(2026, 3, 1), st="draft", h=None)
    second = await scalar(session, meeting, c=s.company_id, d=date(2026, 4, 1), st="draft", h=None)
    async with refused(session, "the minutes number is given when the meeting is held"):
      await run(session, "UPDATE corporate_meetings SET sequence_number = 7 WHERE id = :m", m=first)
    async with refused(session, "a meeting is held before its minutes are signed"):
      await run(session, "UPDATE corporate_meetings SET status = 'signed', held_at = now(), signed_at = now() WHERE id = :m", m=first)
    for m in (first, second):
      await run(session, "UPDATE corporate_meetings SET status = 'held', held_at = now() WHERE id = :m", m=m)
    numbers = [await scalar(session, "SELECT sequence_number FROM corporate_meetings WHERE id = :m", m=m) for m in (first, second)]
    assert numbers == [1, 2]
    async with refused(session, "a held meeting does not go back to draft"):
      await run(session, "UPDATE corporate_meetings SET status = 'draft' WHERE id = :m", m=first)
    async with refused(session, "held or signed minutes are kept"):
      await run(session, "DELETE FROM corporate_meetings WHERE id = :m", m=first)

    decision = "INSERT INTO corporate_decisions (company_id, meeting_id, item_number, kind, title) VALUES (:c, :m, :n, 'ovrigt', 'Beslut') RETURNING id"
    other = await seed_company(session)
    async with refused(session, "CORPORATE_MEETING_NOT_FOUND"):
      await scalar(session, decision, c=other.company_id, m=first, n=1)
    decided = await scalar(session, decision, c=s.company_id, m=first, n=1)
    await run(session, "UPDATE corporate_meetings SET status = 'signed', signed_at = now() WHERE id = :m", m=first)
    async with refused(session, "signed minutes never change"):
      await run(session, "UPDATE corporate_meetings SET notes = 'x' WHERE id = :m", m=first)
    async with refused(session, "the decisions of signed minutes never change"):
      await run(session, "UPDATE corporate_decisions SET title = 'Annat' WHERE id = :d", d=decided)
    async with refused(session, "the decisions of signed minutes never change"):
      await scalar(session, decision, c=s.company_id, m=first, n=2)

  async def test_a_booked_dividend_keeps_its_decision_and_split(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "dividends", "dividends_guard")
    await attach(session, "dividend_distributions", "dividend_distributions_guard")
    dividend = await scalar(
      session,
      """
      INSERT INTO dividends (company_id, decided_on, decided_by, total_amount, record_date, record_date_basis, payment_date, source_account, origin, status, equity_check)
      VALUES (:c, '2026-05-01', 'arsstamma', 10000, '2026-05-01', 'decision_date', '2026-05-15', '2091', 'register', 'decided', '{}'::jsonb) RETURNING id
      """,
      c=s.company_id,
    )
    party = await insert_party(session, s)
    distribution = await scalar(
      session,
      "INSERT INTO dividend_distributions (company_id, dividend_id, party_id, share_count, amount) VALUES (:c, :d, :p, 100, 10000) RETURNING id",
      c=s.company_id,
      d=dividend,
      p=party,
    )
    await run(session, "UPDATE dividends SET status = 'booked' WHERE id = :d", d=dividend)
    async with refused(session, "DIVIDEND_FROZEN: a booked dividend keeps its decision"):
      await run(session, "UPDATE dividends SET total_amount = 20000 WHERE id = :d", d=dividend)
    async with refused(session, "DIVIDEND_FROZEN: the split of a booked dividend"):
      await run(session, "UPDATE dividend_distributions SET amount = 5000 WHERE id = :x", x=distribution)
    async with refused(session, "DIVIDEND_STATUS_INVALID: a booked dividend can only be paid"):
      await run(session, "UPDATE dividends SET status = 'cancelled' WHERE id = :d", d=dividend)
    await run(session, "UPDATE dividends SET status = 'decided' WHERE id = :d", d=dividend)
    await run(session, "UPDATE dividends SET status = 'cancelled' WHERE id = :d", d=dividend)
    async with refused(session, "a cancelled dividend does not change status"):
      await run(session, "UPDATE dividends SET status = 'decided' WHERE id = :d", d=dividend)
    async with refused(session, "a dividend is cancelled, never deleted"):
      await run(session, "DELETE FROM dividends WHERE id = :d", d=dividend)
    async with refused(session, "who and where a dividend came from never change"):
      await run(session, "UPDATE dividends SET origin = 'ledger' WHERE id = :d", d=dividend)

  async def test_a_registered_capital_change_is_frozen(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "capital_changes", "capital_changes_guard")
    change = await scalar(
      session,
      "INSERT INTO capital_changes (company_id, kind, decided_on, decided_by, share_count, share_capital_amount) VALUES (:c, 'nyemission', '2026-02-01', 'extra_stamma', 100, 10000) RETURNING id",
      c=s.company_id,
    )
    await run(session, "UPDATE capital_changes SET share_count = 200 WHERE id = :x", x=change)
    async with refused(session, "what a capital change is never changes"):
      await run(session, "UPDATE capital_changes SET kind = 'fondemission', source_account = '2091' WHERE id = :x", x=change)
    await run(session, "UPDATE capital_changes SET status = 'registered', registered_on = '2026-03-01' WHERE id = :x", x=change)
    async with refused(session, "CAPITAL_CHANGE_FROZEN: a registered capital change keeps its status"):
      await run(session, "UPDATE capital_changes SET status = 'cancelled' WHERE id = :x", x=change)
    async with refused(session, "a booked capital change keeps its figures"):
      await run(session, "UPDATE capital_changes SET share_count = 300 WHERE id = :x", x=change)
    async with refused(session, "a capital change is cancelled, never deleted"):
      await run(session, "DELETE FROM capital_changes WHERE id = :x", x=change)

  async def test_a_beneficial_owner_assessment_is_kept_as_made(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "beneficial_owner_assessments", "beneficial_owner_assessments_append_only")
    assessment = await scalar(
      session,
      "INSERT INTO beneficial_owner_assessments (company_id, assessed_on, basis, conclusion) VALUES (:c, '2026-01-10', 'Aktiebok', 'no_beneficial_owner') RETURNING id",
      c=s.company_id,
    )
    async with refused(session, "BENEFICIAL_OWNER_APPEND_ONLY.*UPDATE refused"):
      await run(session, "UPDATE beneficial_owner_assessments SET basis = 'x' WHERE id = :a", a=assessment)
    async with refused(session, "BENEFICIAL_OWNER_APPEND_ONLY.*DELETE refused"):
      await run(session, "DELETE FROM beneficial_owner_assessments WHERE id = :a", a=assessment)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM beneficial_owner_assessments WHERE id = :a"), {"a": assessment})).rowcount == 1


class Byra:
  def __init__(self, team_id: UUID, client: UUID, member: UUID, viewer: UUID, outsider: UUID) -> None:
    self.team_id, self.client, self.member, self.viewer, self.outsider = team_id, client, member, viewer, outsider


async def byra_team(session: AsyncSession) -> Byra:
  """A byrå team with one client: a team member who writes for it, one who only views it, and a user outside the team."""
  member, viewer, outsider = await insert_user(session), await insert_user(session), await insert_user(session)
  team_id = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=member)
  client = await insert_company(session, member, name="Klient AB", team_id=team_id)
  for user, role in ((member, "admin"), (viewer, "viewer")):
    await run(
      session, "INSERT INTO team_members (team_id, user_id, role, all_companies) VALUES (:t, :u, 'admin', true) ON CONFLICT DO NOTHING", t=team_id, u=user
    )
    await run(
      session,
      "INSERT INTO company_members (company_id, user_id, role) VALUES (:c, :u, :r) ON CONFLICT (company_id, user_id) DO UPDATE SET role = EXCLUDED.role",
      c=client,
      u=user,
      r=role,
    )
  return Byra(team_id, client, member, viewer, outsider)


class TestByraTasks:
  async def test_a_rule_is_written_for_a_client_of_the_team_and_starts_today(self, session: AsyncSession) -> None:
    byra = await byra_team(session)
    await attach(session, "byra_task_rules", "byra_task_rules_guard")
    insert = (
      "INSERT INTO byra_task_rules (team_id, company_id, title, cadence, weekday, starts_on, assignee_user_id) "
      + "VALUES (:t, :c, 'Moms', 'weekly', 1, '2020-01-01', :a) RETURNING id, starts_on, created_by"
    )
    async with as_user(session, byra.viewer):
      async with refused(session, "row-level security policy"):
        await session.execute(text(insert), {"t": byra.team_id, "c": byra.client, "a": None})
    async with as_user(session, byra.member):
      async with refused(session, "the owner is not a member of the team who can write for this client"):
        await session.execute(text(insert), {"t": byra.team_id, "c": byra.client, "a": byra.viewer})
      row = (await session.execute(text(insert), {"t": byra.team_id, "c": byra.client, "a": byra.member})).one()
    today = await scalar(session, "SELECT public.stockholm_today()")
    assert (row.starts_on, row.created_by) == (today, byra.member)
    other = await insert_company(session, byra.member)
    async with refused(session, "the company is not a client of this byrå team"):
      await session.execute(text(insert), {"t": byra.team_id, "c": other, "a": None})
    async with refused(session, "a new schedule is a new rule"):
      await run(session, "UPDATE byra_task_rules SET weekday = 2 WHERE id = :r", r=row.id)
    await run(session, "UPDATE byra_task_rules SET ended_on = '2099-01-01' WHERE id = :r", r=row.id)
    assert await scalar(session, "SELECT ended_on FROM byra_task_rules WHERE id = :r", r=row.id) == today
    async with refused(session, "an ended rule takes no change"):
      await run(session, "UPDATE byra_task_rules SET title = 'Lön' WHERE id = :r", r=row.id)

    await attach(session, "byra_task_completions", "byra_task_completions_guard")
    completion = "INSERT INTO byra_task_completions (rule_id, team_id, company_id, occurrence_date, done_by) VALUES (:r, :t, :c, '2026-06-01', :d) RETURNING team_id, company_id, done_by"
    async with refused(session, "byra_task_completions: no such rule"):
      await session.execute(text(completion), {"r": uuid4(), "t": byra.team_id, "c": byra.client, "d": None})
    async with as_user(session, byra.member):
      done = (await session.execute(text(completion), {"r": row.id, "t": uuid4(), "c": uuid4(), "d": byra.viewer})).one()
    assert tuple(done) == (byra.team_id, byra.client, byra.member)

  async def test_moving_a_company_to_another_team_clears_its_client_number(self, session: AsyncSession) -> None:
    byra = await byra_team(session)
    await attach(session, "companies", "companies_byra_client_number_follows_team")
    await run(session, "UPDATE companies SET byra_client_number = '17' WHERE id = :c", c=byra.client)
    await run(session, "UPDATE companies SET name = 'Klient 2 AB' WHERE id = :c", c=byra.client)
    assert await scalar(session, "SELECT byra_client_number FROM companies WHERE id = :c", c=byra.client) == "17"
    other_team = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Annan byrå', :u, 'byra') RETURNING id", u=byra.member)
    await run(session, "UPDATE companies SET team_id = :t WHERE id = :c", t=other_team, c=byra.client)
    assert await scalar(session, "SELECT byra_client_number FROM companies WHERE id = :c", c=byra.client) is None
    await run(session, "UPDATE companies SET team_id = :t, byra_client_number = '3' WHERE id = :c", t=byra.team_id, c=byra.client)
    assert await scalar(session, "SELECT byra_client_number FROM companies WHERE id = :c", c=byra.client) == "3"


class TestDatedRules:
  async def test_a_booking_review_rule_is_only_archived(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "booking_review_rules", "booking_review_rules_immutable")
    rule = await scalar(
      session,
      "INSERT INTO booking_review_rules (company_id, rule_id, version, created_by, accounts) VALUES (:c, gen_random_uuid(), 1, :u, ARRAY['5410']) RETURNING id",
      c=s.company_id,
      u=s.user_id,
    )
    async with refused(session, "change it with a new version, never in place"):
      await run(session, "UPDATE booking_review_rules SET accounts = ARRAY['5420'] WHERE id = :r", r=rule)
    async with refused(session, "a rule is never deleted"):
      await run(session, "DELETE FROM booking_review_rules WHERE id = :r", r=rule)
    await run(session, "UPDATE booking_review_rules SET revoked_at = now(), revoked_by = :u, revoked_reason = 'archived' WHERE id = :r", u=s.user_id, r=rule)
    async with refused(session, "an archived rule stays archived"):
      await run(session, "UPDATE booking_review_rules SET revoked_reason = 'superseded' WHERE id = :r", r=rule)

  async def test_a_company_grant_is_only_revoked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "company_grants", "company_grants_immutable")
    grant = await scalar(
      session,
      """
      INSERT INTO company_grants (company_id, operation_type, counterparty_key, counterparty_label, version, direction, line_accounts,
                                  amount_limit_sek, accepted_by, accepted_actor_type, category, account_number)
      VALUES (:c, 'categorize_transaction', 'spotify', 'Spotify', 1, 'out', ARRAY['5420', '1930'], 500, :u, 'user', 'expense_software', '5420')
      RETURNING id
      """,
      c=s.company_id,
      u=s.user_id,
    )
    async with refused(session, "a grant is a dated rule"):
      await run(session, "UPDATE company_grants SET amount_limit_sek = 900 WHERE id = :g", g=grant)
    async with refused(session, "a grant is never deleted"):
      await run(session, "DELETE FROM company_grants WHERE id = :g", g=grant)
    await run(session, "UPDATE company_grants SET revoked_at = now(), revoked_by = :u, revoked_reason = 'revoked' WHERE id = :g", u=s.user_id, g=grant)
    async with refused(session, "a revoked grant stays revoked"):
      await run(session, "UPDATE company_grants SET revoked_at = NULL, revoked_reason = NULL WHERE id = :g", g=grant)


class TestDerivedState:
  async def test_an_active_mandate_stamps_the_customers_draft_invoices(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    draft = await insert_invoice(session, s, customer_id, status="draft")
    sent = await insert_invoice(session, s, customer_id)
    await attach(session, "autogiro_mandates", "autogiro_mandates_refresh_drafts")
    mandate = await scalar(
      session,
      "INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source) VALUES (:c, :k, '4711', 'active', 'manual') RETURNING id",
      c=s.company_id,
      k=customer_id,
    )
    payer = "SELECT autogiro_payer_number FROM invoices WHERE id = :i"
    assert (await scalar(session, payer, i=draft), await scalar(session, payer, i=sent)) == ("4711", None)
    await run(session, "UPDATE autogiro_mandates SET status = 'cancelled' WHERE id = :m", m=mandate)
    assert await scalar(session, payer, i=draft) is None

  async def test_closing_a_supplier_invoice_cancels_its_open_payment_orders(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    supplier = await scalar(
      session,
      "INSERT INTO suppliers (user_id, company_id, name, supplier_type, country) VALUES (:u, :c, 'Lev AB', 'swedish_business', 'SE') RETURNING id",
      u=s.user_id,
      c=s.company_id,
    )
    supplier_invoice = (
      "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, "
      + "subtotal, vat_amount, total, paid_amount, remaining_amount) "
      + "VALUES (:u, :c, :s, :n, :ref, '2026-06-01', '2026-07-01', 'approved', 'SEK', 1000, 0, 1000, 0, 1000) RETURNING id"
    )
    first = await scalar(session, supplier_invoice, u=s.user_id, c=s.company_id, s=supplier, n=1, ref="LF-1")
    second = await scalar(session, supplier_invoice, u=s.user_id, c=s.company_id, s=supplier, n=2, ref="LF-2")
    cash = await insert_cash_account(session, s.company_id, "1930")
    order = (
      "INSERT INTO payment_orders (company_id, user_id, purpose, amount, requested_execution_date, cash_account_id, debtor_snapshot, payee_type, payee_name, "
      + "payee_bankgiro, payee_source, reference_type, reference, idempotency_key, supplier_invoice_id, status, provider, end_to_end_id) "
      + "VALUES (:c, :u, 'supplier_invoice', 1000, '2026-06-30', :ca, '{}'::jsonb, 'bankgiro', 'Lev AB', '1234567', 'invoice', 'message', 'LF-1', :k, :i, :st, :p, :e) RETURNING id"
    )
    draft = await scalar(session, order, c=s.company_id, u=s.user_id, ca=cash, k="k1", i=first, st="draft", p=None, e="e1")
    submitted = await scalar(session, order, c=s.company_id, u=s.user_id, ca=cash, k="k2", i=second, st="submitted", p="open_payments", e="e2")
    await attach(session, "supplier_invoices", "cancel_open_payment_orders_for_closed_invoice")
    for invoice in (first, second):
      await run(session, "UPDATE supplier_invoices SET status = 'paid', paid_amount = 1000, remaining_amount = 0 WHERE id = :i", i=invoice)
    status = "SELECT status FROM payment_orders WHERE id = :o"
    assert (await scalar(session, status, o=draft), await scalar(session, status, o=submitted)) == ("cancelled", "submitted")
    events = await session.execute(
      text("SELECT payment_order_id, event_type, detail FROM payment_order_events WHERE company_id = :c ORDER BY event_type"), {"c": s.company_id}
    )
    assert [(r[0], r[1], r[2]) for r in events] == [
      (draft, "cancelled", {"reason": "invoice_paid"}),
      (submitted, "invoice_closed", {"invoice_status": "paid", "provider_payment_id": None}),
    ]

  async def test_a_new_identity_iban_carries_the_payee_iban_that_matched_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    await run(session, "UPDATE cash_accounts SET iban = 'SE11 1111', payee_iban = 'se111111' WHERE id = :a", a=cash)
    await attach(session, "cash_accounts", "cash_accounts_identity_carries_payee_iban")
    await run(session, "UPDATE cash_accounts SET iban = 'SE22 2222' WHERE id = :a", a=cash)
    assert await scalar(session, "SELECT payee_iban FROM cash_accounts WHERE id = :a", a=cash) == "SE222222"
    await run(session, "UPDATE cash_accounts SET payee_iban = 'SE99' WHERE id = :a", a=cash)
    await run(session, "UPDATE cash_accounts SET iban = 'SE33 3333' WHERE id = :a", a=cash)
    assert await scalar(session, "SELECT payee_iban FROM cash_accounts WHERE id = :a", a=cash) == "SE99"

  async def test_a_forecast_row_names_rows_of_its_own_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    await attach(session, "cash_forecast_rows", "cash_forecast_rows_same_company")
    row = (
      "INSERT INTO cash_forecast_rows (company_id, expected_date, amount, direction, category, source, invoice_id, matched_transaction_id, status) "
      + "VALUES (:c, '2026-07-01', 100, 'in', 'revenue', 'manual', :i, :t, :st)"
    )
    foreign_invoice = await insert_invoice(session, other, await insert_customer(session, other))
    async with refused(session, "invoice .* belongs to another company"):
      await run(session, row, c=s.company_id, i=foreign_invoice, t=None, st="open")
    foreign_tx = await insert_transaction(session, other.company_id, other.user_id)
    async with refused(session, "transaction .* belongs to another company"):
      await run(session, row, c=s.company_id, i=None, t=foreign_tx, st="realised")
    await run(session, row, c=s.company_id, i=await insert_invoice(session, s, await insert_customer(session, s)), t=None, st="open")

  async def test_a_template_version_moves_only_with_what_it_books(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    template = await scalar(
      session,
      "INSERT INTO categorization_templates (company_id, user_id, counterparty_name, debit_account, credit_account) VALUES (:c, :u, 'Spotify', '5420', '1930') RETURNING id",
      c=s.company_id,
      u=s.user_id,
    )
    await attach(session, "categorization_templates", "trg_categorization_templates_version")
    version = "SELECT version FROM categorization_templates WHERE id = :t"
    start = await scalar(session, version, t=template)
    await run(session, "UPDATE categorization_templates SET occurrence_count = occurrence_count + 1, version = 99 WHERE id = :t", t=template)
    assert await scalar(session, version, t=template) == start
    await run(session, "UPDATE categorization_templates SET debit_account = '5410' WHERE id = :t", t=template)
    assert await scalar(session, version, t=template) == start + 1

  async def test_previous_inboxes_follow_the_active_one_to_its_new_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    other = await seed_company(session)
    inbox = "INSERT INTO company_inboxes (company_id, local_part, slug_seed, status) VALUES (:c, :l, 'seed', :st) RETURNING id"
    await run(session, "DELETE FROM company_inboxes WHERE company_id IN (:a, :b)", a=s.company_id, b=other.company_id)
    active = await scalar(session, inbox, c=s.company_id, l="active-x", st="active")
    previous = await scalar(session, inbox, c=s.company_id, l="old-x", st="previous")
    deprecated = await scalar(session, inbox, c=s.company_id, l="dep-x", st="deprecated")
    await attach(session, "company_inboxes", "company_inboxes_previous_follow_active")
    await run(session, "UPDATE company_inboxes SET company_id = :c WHERE id = :i", c=other.company_id, i=active)
    owner = "SELECT company_id FROM company_inboxes WHERE id = :i"
    assert (await scalar(session, owner, i=previous), await scalar(session, owner, i=deprecated)) == (other.company_id, s.company_id)


class TestBankLinks:
  async def link(self, session: AsyncSession, s: Seeded, tx: UUID, entry: UUID, amount: int) -> None:
    await run(
      session,
      "INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role) VALUES (:u, :c, :t, :e, :a, 'bank_line')",
      u=s.user_id,
      c=s.company_id,
      t=tx,
      e=entry,
      a=amount,
    )

  async def test_a_voucher_link_never_names_an_opening_balance_or_a_storno(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    await attach(session, "transaction_voucher_links", "check_voucher_link_is_bank_movement")
    opening = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="opening_balance", lines=PAID_OUT)
    async with refused(session, "Cannot link a bank transaction to opening_balance entry"):
      await self.link(session, s, tx, opening, -100)
    await self.link(session, s, tx, await insert_posted_journal_entry(session, s, voucher_number=2, lines=PAID_OUT), -100)

  async def test_a_split_with_lines_of_both_signs_must_sum_to_the_bank_row(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id, amount=-100)
    await attach(session, "transaction_voucher_links", "bank_split_balance_guard")
    first = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    second = await insert_posted_journal_entry(session, s, voucher_number=2, lines=(Line("1930", debit_amount=50), Line("3001", credit_amount=50)))
    await self.link(session, s, tx, first, -150)
    await self.link(session, s, tx, second, 40)
    async with refused(session, "BANK_ANCHOR_SPLIT_UNBALANCED"):
      await commit_checks(session)
    await run(session, "UPDATE transaction_voucher_links SET allocated_amount = 50 WHERE journal_entry_id = :e", e=second)
    await commit_checks(session)

  async def test_a_bank_row_is_not_linked_to_a_storno_or_booked_twice(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await self.link(session, s, tx, booked, -100)
    other = await insert_posted_journal_entry(session, s, voucher_number=2, lines=PAID_OUT)
    async with refused(session, "a second booking would count the bank row twice"):
      await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=other, t=tx)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=booked, t=tx)
    storno = await insert_posted_journal_entry(
      session, s, voucher_number=3, source_type="storno", reverses_id=booked, lines=(Line("1930", debit_amount=100), Line("5410", credit_amount=100))
    )
    fresh = await insert_transaction(session, s.company_id, s.user_id, amount=100)
    async with refused(session, "Cannot link a bank transaction to a storno"):
      await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=storno, t=fresh)


class TestReplacedFunctions:
  async def test_the_settlement_account_counts_bank_accounts_only(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1932")
    await insert_card_account(session, s)
    assert await scalar(session, "SELECT public.bank_anchor_settlement_account(:c, NULL, 'SEK')", c=s.company_id) == "1932"

  async def test_the_payee_json_normalizes_the_iban(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    await run(session, "UPDATE cash_accounts SET payee_iban = ' se45 5000 ' WHERE id = :a", a=cash)
    payee = await scalar(session, "SELECT public.cash_account_payee_json(:a)", a=cash)
    assert payee["iban"] == "SE455000"

  async def test_a_bank_row_named_in_a_posted_booking_context_is_not_movable(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    tx = await insert_transaction(session, s.company_id, s.user_id, cash_account_id=cash)
    movable = "SELECT public.cash_transaction_is_movable(:c, :t)"
    assert await scalar(session, movable, c=s.company_id, t=tx) is True
    await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT, bank_booking_context=await booking_context(session, s, tx))
    assert await scalar(session, movable, c=s.company_id, t=tx) is False

  async def test_a_document_deletion_is_audited(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    unlinked = await insert_document(session, s, None)
    await run(session, "DELETE FROM document_attachments WHERE id = :d", d=unlinked)
    rows = await session.execute(
      text(
        "SELECT record_id, action, description, old_state->>'id' FROM audit_log WHERE table_name = 'document_attachments' AND company_id = :c AND description LIKE 'Deleted %document %'"
      ),
      {"c": s.company_id},
    )
    assert [tuple(r) for r in rows] == [(unlinked, "DELETE", 'Deleted unlinked document "A31_underlag.pdf"', str(unlinked))]
    posted = await insert_document(session, s, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "Cannot delete document linked to a posted journal entry"):
      await run(session, "DELETE FROM document_attachments WHERE id = :d", d=posted)

  async def test_a_document_sent_with_an_invoice_is_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer_id = await insert_customer(session, s)
    document = await insert_document(session, s, None)
    loose = await insert_document(session, s, None)
    # Attached while a draft, then sent: guard_invoice_attachment fixes the attachments of a sent invoice.
    sent = await insert_invoice(session, s, customer_id, status="draft")
    await run(
      session,
      "INSERT INTO invoice_attachments (company_id, invoice_id, document_id) VALUES (:c, :i, :d)",
      c=s.company_id,
      i=sent,
      d=document,
    )
    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :i", i=sent)
    await run(
      session,
      "INSERT INTO invoice_attachments (company_id, invoice_id, document_id) VALUES (:c, :i, :d)",
      c=s.company_id,
      i=await insert_invoice(session, s, customer_id, status="draft"),
      d=loose,
    )
    await attach(session, "document_attachments", "block_invoice_attachment_document_deletion")
    async with refused(session, "document was sent as an attachment with a customer invoice"):
      await run(session, "DELETE FROM document_attachments WHERE id = :d", d=document)
    await run(session, "DELETE FROM invoice_attachments WHERE document_id = :d", d=loose)
    await run(session, "DELETE FROM document_attachments WHERE id = :d", d=loose)

  async def test_the_sie_chunk_audit_names_the_acting_credential(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    sie = await scalar(
      session,
      "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, audit_mode) VALUES (:c, :u, 'a.se', md5(random()::text), 4, 'completed', 'chunk') RETURNING id",
      c=s.company_id,
      u=s.user_id,
    )
    chunk = await scalar(
      session,
      "INSERT INTO sie_import_chunks (import_id, company_id, user_id, phase, chunk_no, payload_hash) VALUES (:i, :c, :u, 'vouchers', 0, 'h') RETURNING id",
      i=sie,
      c=s.company_id,
      u=s.user_id,
    )
    await run(session, "SELECT set_config('app.actor_type', 'api_key', true), set_config('app.actor_label', 'CI-nyckel', true)")
    await run(session, "UPDATE sie_import_chunks SET state = 'completed', result = '{}'::jsonb, completed_at = now() WHERE id = :k", k=chunk)
    row = (
      await session.execute(text("SELECT actor_type, actor_label FROM audit_log WHERE table_name = 'sie_import_chunks' AND record_id = :k"), {"k": chunk})
    ).one()
    assert tuple(row) == ("api_key", "CI-nyckel")

  async def asset(self, session: AsyncSession, s: Seeded, *, opening: bool = False, disposed: bool = False) -> UUID:
    return await scalar(
      session,
      """
      INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, depreciation_method,
                          bas_asset_account, bas_accumulated_account, bas_expense_account, depreciation_start_date, disposed_at, disposed_proceeds)
      VALUES (:u, :c, 'Maskin', 'equipment', '2026-01-01', 100000, 0, 60, 'linear', '1220', '1229', '7832', '2026-01-01',
              CASE WHEN :d THEN DATE '2026-06-30' END, CASE WHEN :d THEN 0 END)
      RETURNING id
      """,
      u=s.user_id,
      c=s.company_id,
      d=disposed,
    )

  async def test_a_posted_impairment_freezes_the_opening_depreciation(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    asset = await self.asset(session, s)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("7730", debit_amount=1000), Line("1229", credit_amount=1000)))
    await run(
      session,
      """
      INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, kind, adjustment_date, fiscal_period_id, amount, reason, expense_account, accumulated_account, journal_entry_id)
      VALUES (:u, :c, :a, 'impairment', '2026-06-30', :fp, 1000, 'Nedskrivning', '7730', '1229', :e)
      """,
      u=s.user_id,
      c=s.company_id,
      a=asset,
      fp=s.fiscal_period_id,
      e=entry,
    )
    opening = "UPDATE assets SET opening_accumulated_depreciation = 5000, opening_depreciation_date = '2026-01-31' WHERE id = :a"
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await run(session, opening, a=asset)
    await run(session, "SELECT set_config('gnubok.asset_components_sync', 'on', true)")
    await run(session, opening, a=asset)

  async def test_a_disposed_asset_keeps_its_depreciation_start(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    asset = await self.asset(session, s, disposed=True)
    async with refused(session, "Cannot modify financial or disposal attributes of a disposed asset"):
      await run(session, "UPDATE assets SET depreciation_start_date = '2026-02-01' WHERE id = :a", a=asset)
    await run(session, "UPDATE assets SET name = 'Såld maskin' WHERE id = :a", a=asset)


class TestPortedDeltas:
  async def test_the_configuration_token_ignores_the_observed_balance_reference(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    cash = await insert_cash_account(session, s.company_id, "1930")
    before = await bank_configuration_token(session, s.company_id)
    await run(session, "UPDATE cash_accounts SET balance_reference = '{\"ref\": \"saldo-2\"}'::jsonb WHERE id = :a", a=cash)
    assert await bank_configuration_token(session, s.company_id) == before
    await run(session, "UPDATE cash_accounts SET ledger_account = '1932' WHERE id = :a", a=cash)
    assert await bank_configuration_token(session, s.company_id) != before

  async def test_the_booking_context_settles_on_the_one_bank_account(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_cash_account(session, s.company_id, "1932")
    await insert_card_account(session, s)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    context = await capture_bank_booking_context(session, s.company_id, [tx])
    assert [c["settlement_account"] for c in context] == ["1932"]

  async def test_an_idle_company_is_claimed_only_for_invoices_created_since_it_went_idle(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id)
    s = Seeded(user_id, company_id, uuid4())
    consent = await scalar(
      session,
      "INSERT INTO provider_consents (company_id, name, status, provider, org_number) VALUES (:c, 'c', 1, 'fortnox', 'org-1') RETURNING id",
      c=company_id,
    )
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 't')", c=consent)
    customer_id = await insert_customer(session, s)
    await run(
      session,
      "INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, status, total, created_at) VALUES (:u, :c, :k, 'old', 'invoice', '2026-01-01', '2026-02-01', 'sent', 100, now() - interval '2 days')",
      u=user_id,
      c=company_id,
      k=customer_id,
    )
    await queue.enqueue_invoice_completion_work(session)
    others = [r[0] for r in await session.execute(text("SELECT company_id FROM invoice_completion_work WHERE company_id <> :c"), {"c": company_id})]
    await run(
      session,
      "UPDATE invoice_completion_work SET idle_until = now() + interval '1 hour', idle_since = now() - interval '1 day' WHERE company_id = :c",
      c=company_id,
    )
    assert await queue.claim_invoice_completion_work(session, uuid4(), others) is None
    await run(
      session,
      "INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, status, total) VALUES (:u, :c, :k, 'new', 'invoice', '2026-01-01', '2026-02-01', 'draft', 100)",
      u=user_id,
      c=company_id,
      k=customer_id,
    )
    claimed = await queue.claim_invoice_completion_work(session, uuid4(), others)
    assert claimed is not None and claimed["company_id"] == company_id and claimed["idle_until"] is None and claimed["idle_since"] is None

  async def test_a_new_provider_account_restarts_the_entries_retry_schedule(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id)
    s = Seeded(user_id, company_id, uuid4())
    consent = await scalar(
      session,
      "INSERT INTO provider_consents (company_id, name, status, provider, org_number) VALUES (:c, 'c', 1, 'fortnox', 'org-1') RETURNING id",
      c=company_id,
    )
    await run(session, "INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:c, 'fortnox', 't')", c=consent)
    customer_id = await insert_customer(session, s)
    invoice = "INSERT INTO invoices (user_id, company_id, customer_id, invoice_number, document_type, invoice_date, due_date, status, total) VALUES (:u, :c, :k, :n, 'invoice', '2026-01-01', '2026-02-01', 'sent', 100) RETURNING id"
    await scalar(session, invoice, u=user_id, c=company_id, k=customer_id, n="open")
    retried = await scalar(session, invoice, u=user_id, c=company_id, k=customer_id, n="retried")
    await queue.enqueue_invoice_completion_work(session)
    others = [r[0] for r in await session.execute(text("SELECT company_id FROM invoice_completion_work WHERE company_id <> :c"), {"c": company_id})]
    assert await queue.claim_invoice_completion_work(session, uuid4(), others) is not None
    await run(
      session,
      "INSERT INTO invoice_completion_entries (company_id, invoice_id, outcome, attempts, next_attempt_at) VALUES (:c, :i, 'failed', 3, now() + interval '2 hours')",
      c=company_id,
      i=retried,
    )
    entry = "SELECT attempts, next_attempt_at <= now() FROM invoice_completion_entries WHERE invoice_id = :i"
    release = "UPDATE invoice_completion_work SET lease_until = NULL, worker_id = NULL WHERE company_id = :c"

    await run(session, release, c=company_id)
    assert await queue.claim_invoice_completion_work(session, uuid4(), others) is not None
    assert tuple((await session.execute(text(entry), {"i": retried})).one()) == (3, False)

    await run(session, release, c=company_id)
    await run(session, "UPDATE provider_consents SET org_number = 'org-2' WHERE id = :c", c=consent)
    claimed = await queue.claim_invoice_completion_work(session, uuid4(), others)
    assert claimed is not None and claimed["account_key"] == "org2"
    assert tuple((await session.execute(text(entry), {"i": retried})).one()) == (0, True)


async def insert_correction(session: AsyncSession, s: Seeded, corrects: UUID, voucher_number: int, lines: tuple[Line, ...]) -> UUID:
  """A posted verifikat whose correction_of_id names `corrects` (the third step of a storno-and-correct)."""
  entry = await insert_draft_journal_entry(session, s, voucher_number=voucher_number, source_type="manual")
  await run(session, "UPDATE journal_entries SET correction_of_id = :o WHERE id = :e", o=corrects, e=entry)
  await insert_lines(session, entry, lines)
  await post(session, entry)
  return entry


async def reverse(session: AsyncSession, s: Seeded, entry: UUID, voucher_number: int, lines: tuple[Line, ...]) -> None:
  storno = await insert_posted_journal_entry(session, s, voucher_number=voucher_number, source_type="storno", reverses_id=entry, lines=lines)
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :e", s=storno, e=entry)


STORNO_OUT = (Line("1930", debit_amount=100), Line("5410", credit_amount=100))


class TestStandingCorrection:
  async def test_a_reversed_bank_booking_anchors_on_its_standing_correction(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=PAID_OUT)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=booked, t=tx)
    anchors = "SELECT journal_entry_id, via FROM bank_row_anchors WHERE company_id = :c AND transaction_id = :t"
    assert [tuple(r) for r in await session.execute(text(anchors), {"c": s.company_id, "t": tx})] == [(booked, "pointer")]

    await reverse(session, s, booked, 2, STORNO_OUT)
    assert await scalar(session, "SELECT public.standing_correction(:e)", e=booked) is None
    assert (await session.execute(text(anchors), {"c": s.company_id, "t": tx})).all() == []
    first = await insert_correction(session, s, booked, 3, PAID_OUT)
    assert await scalar(session, "SELECT public.standing_correction(:e)", e=booked) == first
    assert [tuple(r) for r in await session.execute(text(anchors), {"c": s.company_id, "t": tx})] == [(first, "pointer")]

    await reverse(session, s, first, 4, STORNO_OUT)
    second = await insert_correction(session, s, first, 5, PAID_OUT)
    assert await scalar(session, "SELECT public.standing_correction(:e)", e=booked) == second

  async def test_a_correction_off_the_bank_accounts_is_not_standing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("5410", debit_amount=100), Line("2440", credit_amount=100)))
    await reverse(session, s, booked, 2, (Line("2440", debit_amount=100), Line("5410", credit_amount=100)))
    await insert_correction(session, s, booked, 3, (Line("5420", debit_amount=100), Line("2440", credit_amount=100)))
    assert await scalar(session, "SELECT public.standing_correction(:e)", e=booked) is None
    card = await insert_card_account(session, s)
    ledger = await scalar(session, "SELECT ledger_account FROM cash_accounts WHERE id = :a", a=card)
    other = await insert_posted_journal_entry(session, s, voucher_number=4, lines=(Line("5410", debit_amount=100), Line("2440", credit_amount=100)))
    await reverse(session, s, other, 5, (Line("2440", debit_amount=100), Line("5410", credit_amount=100)))
    on_card = await insert_correction(session, s, other, 6, (Line("5410", debit_amount=100), Line(ledger, credit_amount=100)))
    assert await scalar(session, "SELECT public.standing_correction(:e)", e=other) == on_card


async def insert_employee(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO employees (user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start, monthly_salary, tax_table_number)
    VALUES (:u, :c, 'Test', 'Person', '199001011234', '1234', '2026-01-01', 30000, 32) RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
  )


class TestAuditTriggers:
  async def rows(self, session: AsyncSession, table: str, record: UUID) -> list[tuple]:
    rows = await session.execute(
      text(
        "SELECT action, description, new_state, old_state, actor_type, actor_label, user_id FROM audit_log "
        + "WHERE table_name = :t AND record_id = :r AND description NOT LIKE '%record' ORDER BY created_at, xmin::text::bigint"
      ),
      {"t": table, "r": record},
    )
    return [tuple(r) for r in rows]

  async def test_the_employee_pay_basis_is_audited_and_nothing_else(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "employees", "audit_employees_pay_basis")
    async with session.begin_nested():
      employee = await insert_employee(session, s)
    created = await self.rows(session, "employees", employee)
    assert [(r[0], r[1]) for r in created] == [("INSERT", "Created employee pay basis")]
    assert created[0][2]["monthly_salary"] == 30000 and created[0][2]["first_name"] == "Test"
    assert "personnummer" not in created[0][2] and created[0][3] is None
    async with session.begin_nested():
      await run(session, "UPDATE employees SET first_name = 'Testa', email = 'a@example.com' WHERE id = :e", e=employee)
    assert len(await self.rows(session, "employees", employee)) == 1
    async with session.begin_nested():
      await run(session, "SELECT set_config('app.actor_type', 'api_key', true), set_config('app.actor_label', 'Lönenyckel', true)")
      await run(session, "UPDATE employees SET monthly_salary = 32000 WHERE id = :e", e=employee)
    updated = (await self.rows(session, "employees", employee))[-1]
    assert (updated[0], updated[1], updated[3]["monthly_salary"], updated[2]["monthly_salary"], updated[4], updated[5], updated[6]) == (
      "UPDATE",
      "Updated employee pay basis",
      30000,
      32000,
      "api_key",
      "Lönenyckel",
      s.user_id,
    )
    await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")
    await run(session, "UPDATE employees SET monthly_salary = 33000 WHERE id = :e", e=employee)
    assert len(await self.rows(session, "employees", employee)) == 2

  async def test_a_service_account_is_audited_when_created_and_revoked(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "service_accounts", "audit_service_accounts")
    async with session.begin_nested():
      account = await scalar(
        session,
        "INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, 'Lönerobot', :u, :u) RETURNING id",
        c=s.company_id,
        u=s.user_id,
      )
    revoker = await insert_user(session)
    async with session.begin_nested():
      await run(session, "UPDATE service_accounts SET revoked_at = now(), revoked_by = :r WHERE id = :a", r=revoker, a=account)
    rows = await self.rows(session, "service_accounts", account)
    assert [(r[0], r[1], r[6], r[3] is None) for r in rows] == [
      ("INSERT", 'Created service account "Lönerobot"', s.user_id, True),
      ("UPDATE", 'Revoked service account "Lönerobot"', revoker, False),
    ]


class TestCounterpartySetoffs:
  async def setoff(self, session: AsyncSession, s: Seeded) -> UUID:
    customer = await insert_customer(session, s)
    invoice = await insert_invoice(session, s, customer)
    supplier = await scalar(
      session,
      "INSERT INTO suppliers (user_id, company_id, name, supplier_type, country) VALUES (:u, :c, 'Kund och leverantör AB', 'swedish_business', 'SE') RETURNING id",
      u=s.user_id,
      c=s.company_id,
    )
    supplier_invoice = await scalar(
      session,
      "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, "
      + "subtotal, vat_amount, total, paid_amount, remaining_amount) "
      + "VALUES (:u, :c, :s, 1, 'LF-1', '2026-06-01', '2026-07-01', 'approved', 'SEK', 1000, 0, 1000, 0, 1000) RETURNING id",
      u=s.user_id,
      c=s.company_id,
      s=supplier,
    )
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("2440", debit_amount=400), Line("1510", credit_amount=400)))
    payment = await insert_payment(session, s, invoice, source="setoff")
    supplier_payment = await scalar(
      session,
      "INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency) VALUES (:u, :c, :i, '2026-06-10', 400, 'SEK') RETURNING id",
      u=s.user_id,
      c=s.company_id,
      i=supplier_invoice,
    )
    return await scalar(
      session,
      """
      INSERT INTO counterparty_setoffs (id, company_id, user_id, party_id, invoice_id, supplier_invoice_id, amount, setoff_date, journal_entry_id,
                                        invoice_payment_id, supplier_invoice_payment_id)
      VALUES (gen_random_uuid(), :c, :u, :p, :i, :si, 400, '2026-06-10', :e, :ip, :sp) RETURNING id
      """,
      c=s.company_id,
      u=s.user_id,
      p=await insert_party(session, s, "Kund och leverantör AB"),
      i=invoice,
      si=supplier_invoice,
      e=entry,
      ip=payment,
      sp=supplier_payment,
    )

  async def test_a_setoff_only_goes_from_booked_to_reversed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    setoff = await self.setoff(session, s)
    await attach(session, "counterparty_setoffs", "counterparty_setoffs_guard")
    async with refused(session, "SETOFF_DELETE_BLOCKED"):
      await run(session, "DELETE FROM counterparty_setoffs WHERE id = :x", x=setoff)
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(session, "UPDATE counterparty_setoffs SET amount = 300 WHERE id = :x", x=setoff)
    storno = await insert_posted_journal_entry(
      session, s, voucher_number=2, source_type="storno", lines=(Line("1510", debit_amount=400), Line("2440", credit_amount=400))
    )
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(
        session,
        "UPDATE counterparty_setoffs SET status = 'reversed', reversed_at = now(), reversal_journal_entry_id = :r, note = 'x' WHERE id = :x",
        r=storno,
        x=setoff,
      )
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(
        session,
        "UPDATE counterparty_setoffs SET status = 'reversed', reversed_at = now(), reversal_journal_entry_id = :r, amount = 300 WHERE id = :x",
        r=storno,
        x=setoff,
      )
    await run(
      session, "UPDATE counterparty_setoffs SET status = 'reversed', reversed_at = now(), reversal_journal_entry_id = :r WHERE id = :x", r=storno, x=setoff
    )
    async with refused(session, "SETOFF_IMMUTABLE"):
      await run(session, "UPDATE counterparty_setoffs SET reversed_at = now() + interval '1 day' WHERE id = :x", x=setoff)


class TestSandboxTeardown:
  async def test_the_teardown_removes_the_collections_trail_and_the_documents(self, session: AsyncSession) -> None:
    c = await collections(session)
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)",
      c=c.s.company_id,
      u=c.s.user_id,
    )
    await attach(session, "collection_case_events", "collection_case_event_company_guard", "collection_case_events_immutable")
    await attach(session, "collection_connection_events", "collection_connection_events_immutable")
    await attach(session, "invoice_payments", "collection_forward_payment_inserted", "collection_forward_payment_deleted", "block_delete_collected_payment")
    await run(
      session,
      "INSERT INTO collection_case_events (company_id, case_id, occurred_at, kind, label) VALUES (:c, :k, now(), 'note', 'Brev')",
      c=c.s.company_id,
      k=c.case_id,
    )
    await run(
      session, "INSERT INTO collection_connection_events (company_id, connection_id, to_state) VALUES (:c, :n, 'active')", c=c.s.company_id, n=c.connection_id
    )
    await run(
      session,
      "INSERT INTO collection_collected_payments (company_id, case_id, invoice_id, provider_payment_ref, paid_at, capital_paid) VALUES (:c, :k, :i, 'p-1', '2026-06-20', 100)",
      c=c.s.company_id,
      k=c.case_id,
      i=c.invoice_id,
    )
    await run(
      session,
      "INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok) VALUES (:c, :n, 's-1', '2026-06-30', 100, 'SEK', true)",
      c=c.s.company_id,
      n=c.connection_id,
    )
    await insert_payment(session, c.s, c.invoice_id)
    await insert_payment(session, c.s, c.invoice_id, source="collections", amount=100)
    document = await insert_document(session, c.s, None)

    assert await scalar(session, "SELECT public.cleanup_sandbox_user(:u)", u=c.s.user_id) is not None
    for table in (
      "collection_cases",
      "collection_case_events",
      "collection_connections",
      "collection_connection_events",
      "collection_collected_payments",
      "collection_settlements",
      "collection_payment_forwards",
      "invoice_payments",
      "invoices",
      "companies",
    ):
      column = "id" if table == "companies" else "company_id"
      assert await scalar(session, f"SELECT count(*) FROM {table} WHERE {column} = :c", c=c.s.company_id) == 0, table
    assert await scalar(session, "SELECT count(*) FROM document_attachments WHERE id = :d", d=document) == 0
