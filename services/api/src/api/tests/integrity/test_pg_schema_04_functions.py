# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The SQL functions revision 0009_platform_schema_04 keeps, and the two Python ports whose SQL changed at the pin.

The chunk's trigger functions (guards, append-only trails, derived state) stay in SQL with the helpers they and
operators call. Their triggers are platform.schema.06's rows, so each case attaches the head trigger
(docs/port/schema/accounted_public_schema.sql) inside the test's transaction when the database does not have it yet,
as test_pg_schema_03_functions does. The fifteen replaced functions are exercised on their existing triggers, on the
lines the pin changed.
"""

import json
from datetime import date
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.fiscal_year_reset_rpc import fiscal_year_reset_snapshot
from api.invoices import completion_work as queue
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_company,
  insert_company_member,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_lines,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.integrity.test_pg_schema_03_functions import (
  attach,
  booking_context,
  collections,
  insert_connection,
  insert_customer,
  insert_invoice,
  insert_payment,
  run,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SALE = (Line("1510", debit_amount=1000), Line("3001", credit_amount=1000))

KEPT = [
  "collection_obligation_counts",
  "contract_revenue_account_in_use",
  "contract_revenue_entry_ids",
  "enforce_asset_start_after_posting",
  "enforce_budget_identity_and_default",
  "enforce_budget_line_month",
  "enforce_contract_revenue_account",
  "enforce_dimension_registry_guards",
  "enforce_dimension_value_retention",
  "enforce_entry_date_in_fiscal_period",
  "enforce_fiscal_year_law",
  "enforce_payment_order_batch_lifecycle",
  "enforce_payment_order_lifecycle",
  "enforce_pending_operations_immutability",
  "enforce_pending_operations_input_frozen",
  "enforce_pending_operations_no_delete",
  "enforce_salary_payment_file_version",
  "event_data_without_personal_details",
  "event_log_append_only",
  "event_outbox_async_counts",
  "event_outbox_shadow_counts",
  "fiscal_year_framework",
  "flag_sie_next_period_review",
  "freeze_salary_payment_order",
  "guard_asset_components",
  "guard_asset_components_impairment",
  "guard_asset_components_projection",
  "guard_asset_value_adjustments",
  "guard_bank_booking_context",
  "guard_bank_configuration_writer",
  "guard_bank_connection_aggregator",
  "guard_bank_provider_session_claim",
  "guard_bank_row_single_booking",
  "guard_cash_transaction_anchor",
  "guard_cash_transaction_binding",
  "guard_collected_payment_source",
  "guard_collection_connection_lifecycle",
  "guard_collections_batch_insert",
  "guard_company_sending_domain_tenant_write",
  "guard_contract_revenue_bookings",
  "guard_counterparty_setoff_voucher_date",
  "guard_counterparty_setoff_voucher_lines",
  "guard_customer_loss_voucher_date",
  "guard_customer_loss_voucher_lines",
  "guard_deferred_tax_items",
  "guard_depreciation_schedule_components",
  "guard_document_storage_path",
  "guard_fiscal_period_close_lock",
  "guard_fiscal_period_redate_budgets",
  "guard_fiscal_period_redate_entries",
  "guard_invoice_attachment",
  "guard_invoice_number_value",
  "guard_invoice_underlag",
  "guard_invoice_written_off_status",
  "guard_k3_transitions",
  "guard_kontantmetod_carried_cash_entry",
  "guard_kontantmetod_carried_payment_row",
  "guard_kontantmetod_carry_delete",
  "guard_kontantmetod_carry_link",
  "guard_kontantmetod_cutoff_entry",
  "guard_payment_order_delete",
  "guard_payment_order_event_change",
  "guard_reconciliation_attachment_storage_path",
  "guard_reminder_batch_insert",
  "guard_reminders_automatic",
  "guard_salary_run_payment_file_version",
  "guard_self_billing_identity",
  "guard_sie_company_lock_date",
  "guard_supplier_invoice_attest_marker",
  "guard_transition_split_components",
  "guard_voucher_sequence_writer",
  "inherit_supplier_auto_debit",
  "inventory_count_rows_guard",
  "inventory_counts_guard",
  "invoice_write_offs_immutable",
  "invoices_converted_source_guard",
  "invoices_freeze_ore_rounding",
  "invoices_sync_autogiro_payer_number",
  "issue_oauth_partner_client_secret",
  "join_byra_team_on_allowlist_role",
  "join_byra_teams_for_user",
  "k3_transition_is_committed",
  "keep_contract_revenue_account_outside_vat",
  "kontantmetod_carry_on_restore",
  "kontantmetod_carry_on_reversal",
  "kontantmetod_live_carry",
  "ledger_account_days_drift",
  "ledger_account_days_lock_key",
]
NOT_IN_SQL = [
  "enforce_company_invitation_role",
  "enqueue_invoice_completion_work",
  "fiscal_framework_on",
  "fiscal_period_framework_evidence",
  "fiscal_year_reopen_snapshot",
  "fiscal_year_reset_snapshot",
  "fx_deviation_too_large",
  "get_account_budget_line_counts",
  "grant_counterparty_key",
  "grant_item_account_allowed",
  "grant_names_counterparty",
  "grant_period_open",
  "imported_voucher_counterparty",
  "invoice_number_series_position",
  "invoice_settlement_line",
  "invoice_voucher_books_sale",
  "is_booked",
  "join_byra_teams_on_confirmed_email",
  "ledger_account_days_ready",
]


async def rows(session: AsyncSession, sql: str, **params: object) -> list[tuple]:
  return [tuple(r) for r in await session.execute(text(sql), params)]


class TestTheChunksFunctions:
  @pytest.mark.parametrize("name", KEPT)
  async def test_is_kept_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 1

  @pytest.mark.parametrize("name", NOT_IN_SQL)
  async def test_is_not_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 0

  async def test_the_invitation_role_trigger_is_gone_and_the_check_refuses_an_owner(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_trigger WHERE tgname = 'enforce_company_invitation_role'") == 0
    s = await seed_company(session)
    invite = "INSERT INTO company_invitations (company_id, invited_by, email, role, token_hash, expires_at) VALUES (:c, :u, :e, :r, md5(:e), now() + interval '7 days')"
    async with refused(session, "company_invitations_role_check") as r:
      await run(session, invite, c=s.company_id, u=s.user_id, e="agare@example.se", r="owner")
    assert r.sqlstate == "23514"
    await run(session, invite, c=s.company_id, u=s.user_id, e="admin@example.se", r="admin")


async def insert_budget(session: AsyncSession, s: Seeded, *, name: str = "Budget 2026", is_default: bool = False, period_id: UUID | None = None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO budgets (company_id, user_id, fiscal_period_id, name, is_default) VALUES (:c, :u, :fp, :n, :d) RETURNING id",
    c=s.company_id,
    u=s.user_id,
    fp=period_id or s.fiscal_period_id,
    n=name,
    d=is_default,
  )


async def insert_budget_line(session: AsyncSession, s: Seeded, budget_id: UUID, month: str, *, account: str = "3001", amount: int = 100) -> UUID:
  await run(
    session,
    "INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance) VALUES (:u, :c, :a, 'Försäljning', 3, 'revenue', 'credit') ON CONFLICT DO NOTHING",
    u=s.user_id,
    c=s.company_id,
    a=account,
  )
  return await scalar(
    session,
    "INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, :a, CAST(CAST(:m AS text) AS date), :amt) RETURNING id",
    b=budget_id,
    c=s.company_id,
    a=account,
    m=month,
    amt=amount,
  )


class TestBudgets:
  async def test_a_budget_keeps_its_year_and_one_default_per_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "budgets", "enforce_budget_identity_and_default")
    first = await insert_budget(session, s, name="Första", is_default=True)
    second = await insert_budget(session, s, name="Andra", is_default=True)
    assert await rows(session, "SELECT name, is_default FROM budgets WHERE company_id = :c ORDER BY name", c=s.company_id) == [
      ("Andra", True),
      ("Första", False),
    ]
    await run(session, "UPDATE budgets SET is_default = true WHERE id = :b", b=first)
    assert await scalar(session, "SELECT is_default FROM budgets WHERE id = :b", b=second) is False
    other_year = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    async with refused(session, "En budget kan inte flyttas till ett annat räkenskapsår eller företag") as r:
      await run(session, "UPDATE budgets SET fiscal_period_id = :fp WHERE id = :b", fp=other_year, b=first)
    assert r.sqlstate == "23514"

  async def test_a_line_lies_inside_its_year_and_not_on_an_archived_budget(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "budget_lines", "enforce_budget_line_month")
    budget = await insert_budget(session, s)
    await insert_budget_line(session, s, budget, "2026-12-01")
    async with refused(session, 'Månaden 2027-01 ligger utanför räkenskapsåret 2026-01-01 till 2026-12-31 som budgeten "Budget 2026" gäller.'):
      await insert_budget_line(session, s, budget, "2027-01-01")
    archived = await insert_budget(session, s, name="Gammal")
    await run(session, "UPDATE budgets SET archived_at = now() WHERE id = :b", b=archived)
    async with refused(session, 'Budgeten "Gammal" är arkiverad och kan inte ändras. Återställ den först.'):
      await insert_budget_line(session, s, archived, "2026-03-01")

  async def test_a_year_is_not_redated_away_from_its_budget_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "fiscal_periods", "guard_fiscal_period_redate_budgets")
    budget = await insert_budget(session, s)
    await insert_budget_line(session, s, budget, "2026-12-01")
    async with refused(session, 'Budget "Budget 2026" har belopp för månader utanför räkenskapsåret 2026-01-01 till 2026-11-30'):
      await run(session, "UPDATE fiscal_periods SET period_end = '2026-11-30' WHERE id = :fp", fp=s.fiscal_period_id)
    await run(session, "UPDATE fiscal_periods SET period_start = '2026-02-01' WHERE id = :fp", fp=s.fiscal_period_id)


async def insert_account(session: AsyncSession, s: Seeded, number: str, *, vat_rate: str | None = "0", vat_treatment: str | None = None) -> None:
  await run(
    session,
    """
    INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, default_vat_rate, default_vat_treatment)
    VALUES (:u, :c, :n, 'Upparbetad intäkt', 3, 'revenue', 'credit', CAST(:rate AS numeric), :t)
    """,
    u=s.user_id,
    c=s.company_id,
    n=number,
    rate=vat_rate,
    t=vat_treatment,
  )


async def insert_contract_revenue_settings(session: AsyncSession, s: Seeded, account: str) -> None:
  await run(session, "INSERT INTO contract_revenue_settings (company_id, user_id, revenue_account) VALUES (:c, :u, :a)", c=s.company_id, u=s.user_id, a=account)


async def insert_contract_revenue_booking(session: AsyncSession, s: Seeded, entry_id: UUID, account: str) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO contract_revenue_bookings (company_id, fiscal_period_id, journal_entry_id, balansdag, method, revenue_account, accounts, contracts, positions, targets, held_before)
    VALUES (:c, :fp, :e, '2026-12-31', 'successiv', :a, '{}', '[]', '[]', '{}', '{}') RETURNING id
    """,
    c=s.company_id,
    fp=s.fiscal_period_id,
    e=entry_id,
    a=account,
  )


class TestContractRevenue:
  async def test_the_revenue_account_is_outside_vat_and_used_only_by_the_register(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "contract_revenue_settings", "enforce_contract_revenue_account")
    async with refused(session, "Konto 3640 ska finnas i kontoplanen utan momskod och momsruta och med momssats 0"):
      await insert_contract_revenue_settings(session, s, "3640")
    await insert_account(session, s, "3640", vat_rate="0.25")
    async with refused(session, "Konto 3640 ska finnas i kontoplanen"):
      await insert_contract_revenue_settings(session, s, "3640")
    await insert_account(session, s, "3620")
    await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("1510", debit_amount=100), Line("3620", credit_amount=100)))
    async with refused(session, "CONTRACT_REVENUE_ACCOUNT_IN_USE") as r:
      await insert_contract_revenue_settings(session, s, "3620")
    assert r.sqlstate == "PT409"
    await insert_account(session, s, "3630")
    await insert_contract_revenue_settings(session, s, "3630")

  async def test_the_registers_own_verifikat_do_not_count_as_use(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await insert_account(session, s, "3620")
    lines = (Line("1620", debit_amount=100), Line("3620", credit_amount=100))
    booked = await insert_posted_journal_entry(session, s, voucher_number=1, lines=lines)
    await insert_contract_revenue_booking(session, s, booked, "3620")
    in_use = "SELECT public.contract_revenue_account_in_use(:c, '3620')"
    assert await scalar(session, in_use, c=s.company_id) is False
    assert await rows(session, "SELECT * FROM public.contract_revenue_entry_ids(:c)", c=s.company_id) == [(booked,)]
    await insert_posted_journal_entry(session, s, voucher_number=2, lines=lines)
    assert await scalar(session, in_use, c=s.company_id) is True

  async def test_a_booking_is_never_updated_and_deleted_only_when_sanctioned(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "contract_revenue_bookings", "guard_contract_revenue_bookings")
    await insert_account(session, s, "3620")
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=(Line("1620", debit_amount=100), Line("3620", credit_amount=100)))
    booking = await insert_contract_revenue_booking(session, s, entry, "3620")
    async with refused(session, "A contract revenue booking is never updated"):
      await run(session, "UPDATE contract_revenue_bookings SET balansdag = '2026-12-30' WHERE id = :b", b=booking)
    async with refused(session, "Cannot delete a posted contract revenue booking"):
      await run(session, "DELETE FROM contract_revenue_bookings WHERE id = :b", b=booking)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM contract_revenue_bookings WHERE id = :b"), {"b": booking})).rowcount == 1

  async def test_the_register_account_keeps_no_vat_code(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "chart_of_accounts", "keep_contract_revenue_account_outside_vat")
    await insert_account(session, s, "3620")
    await insert_contract_revenue_settings(session, s, "3620")
    async with refused(session, "Konto 3620 tar upparbetade intäkter och står utanför momsdeklarationen"):
      await run(session, "UPDATE chart_of_accounts SET default_vat_rate = 0.25 WHERE company_id = :c AND account_number = '3620'", c=s.company_id)
    await run(session, "UPDATE chart_of_accounts SET account_name = 'Ny' WHERE company_id = :c AND account_number = '3620'", c=s.company_id)
    await insert_account(session, s, "3010", vat_rate="0.25", vat_treatment="standard_25")


class TestFiscalPeriods:
  async def test_an_entry_dates_inside_its_year_unless_it_reverses_on_the_originals_date(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "journal_entries", "zz_enforce_entry_date_in_fiscal_period")
    async with refused(session, "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD: verifikationsdatumet 2027-01-05 ligger utanför räkenskapsåret 2026") as r:
      await insert_draft_journal_entry(session, s, entry_date=date(2027, 1, 5))
    assert r.sqlstate == "23514"
    entry = await insert_draft_journal_entry(session, s)
    async with refused(session, "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"):
      await run(session, "UPDATE journal_entries SET entry_date = '2025-12-31' WHERE id = :e", e=entry)
    await run(session, "UPDATE journal_entries SET status = 'cancelled', entry_date = '2025-12-31' WHERE id = :e", e=entry)

  async def test_a_storno_dated_as_its_original_passes_outside_the_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # A misdated legacy row, written with the guard off as Accounted's insertLegacyEntry does.
    await run(session, "ALTER TABLE journal_entries DISABLE TRIGGER zz_enforce_entry_date_in_fiscal_period")
    original = await insert_draft_journal_entry(session, s, entry_date=date(2027, 1, 2))
    await run(session, "ALTER TABLE journal_entries ENABLE TRIGGER zz_enforce_entry_date_in_fiscal_period")
    await attach(session, "journal_entries", "zz_enforce_entry_date_in_fiscal_period")
    insert = "INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_number, voucher_series, entry_date, description, source_type, status, reverses_id) VALUES (:u, :c, :fp, 0, 'A', :d, 'Storno', 'storno', 'draft', :r)"
    await run(session, insert, u=s.user_id, c=s.company_id, fp=s.fiscal_period_id, d=date(2027, 1, 2), r=original)
    async with refused(session, "ENTRY_DATE_OUTSIDE_FISCAL_PERIOD"):
      await run(session, insert, u=s.user_id, c=s.company_id, fp=s.fiscal_period_id, d=date(2027, 1, 3), r=original)

  async def test_a_year_is_at_most_18_months_and_a_sole_traders_is_the_calendar_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "fiscal_periods", "enforce_fiscal_year_law")
    async with refused(session, "FISCAL_PERIOD_TOO_LONG: räkenskapsåret 2027-01-01 till 2028-07-31 är 19 månader, högst 18"):
      await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2028, 7, 31), name="lång")
    await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2028, 6, 30), name="förlängt")
    user = await insert_user(session)
    firm = await insert_company(session, user, entity_type="enskild_firma")
    await insert_company_member(session, firm, user)
    async with refused(session, "FISCAL_PERIOD_ENSKILD_FIRMA_CALENDAR_YEAR: enskild firma måste ha slutdatum 31 december"):
      await insert_fiscal_period(session, user, firm, period_start=date(2026, 1, 1), period_end=date(2026, 11, 30))
    await insert_fiscal_period(session, user, firm, period_start=date(2026, 3, 1), period_end=date(2026, 12, 31))
    async with refused(session, "bara det första räkenskapsåret får börja efter 1 januari"):
      await insert_fiscal_period(session, user, firm, period_start=date(2027, 2, 1), period_end=date(2027, 12, 31), name="2027")

  async def test_a_year_is_not_redated_away_from_its_verifikat(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "fiscal_periods", "guard_fiscal_period_redate_entries")
    await insert_draft_journal_entry(session, s, entry_date=date(2026, 12, 15))
    async with refused(session, "FISCAL_PERIOD_DATES_BLOCKED: 1 verifikationer skulle hamna utanför räkenskapsåret 2026-01-01 till 2026-11-30"):
      await run(session, "UPDATE fiscal_periods SET period_end = '2026-11-30' WHERE id = :fp", fp=s.fiscal_period_id)
    await run(session, "UPDATE fiscal_periods SET period_start = '2026-02-01' WHERE id = :fp", fp=s.fiscal_period_id)


async def insert_cash(session: AsyncSession, s: Seeded) -> UUID:
  existing = await scalar(session, "SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'", c=s.company_id)
  return existing or await scalar(
    session,
    "INSERT INTO cash_accounts (company_id, ledger_account, currency, kind, source, enabled) VALUES (:c, '1930', 'SEK', 'bank', 'manual', true) RETURNING id",
    c=s.company_id,
  )


async def insert_tax_order(session: AsyncSession, s: Seeded, *, status: str = "draft", batch_id: UUID | None = None) -> UUID:
  """A skattekonto payment order (the purpose without a supplier invoice or a salary run)."""
  return await scalar(
    session,
    """
    INSERT INTO payment_orders (company_id, user_id, purpose, amount, requested_execution_date, cash_account_id, debtor_snapshot, payee_type, payee_bankgiro,
                                payee_name, payee_source, reference_type, reference, idempotency_key, status, batch_id)
    VALUES (:c, :u, 'skattekonto', 1000, '2026-06-12', :cash, '{}', 'bankgiro', '50501055', 'Skatteverket', 'skatteverket', 'ocr', '1655667788', :k, :st, :b)
    RETURNING id
    """,
    c=s.company_id,
    u=s.user_id,
    cash=await insert_cash(session, s),
    k=uuid4().hex,
    st=status,
    b=batch_id,
  )


async def insert_order_batch(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO payment_order_batches (company_id, user_id, provider, signing_target, order_count, total_amount, currency) VALUES (:c, :u, 'open_payments', 'payment', 1, 1000, 'SEK') RETURNING id",
    c=s.company_id,
    u=s.user_id,
  )


class TestPaymentOrders:
  async def test_an_order_moves_only_along_its_lifecycle_and_its_instruction_freezes_after_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_orders", "enforce_payment_order_lifecycle")
    order = await insert_tax_order(session, s)
    await run(session, "UPDATE payment_orders SET amount = 1200 WHERE id = :o", o=order)
    async with refused(session, "payment_orders: status draft cannot move to executed"):
      await run(session, "UPDATE payment_orders SET status = 'executed' WHERE id = :o", o=order)
    async with refused(session, "payment_orders: identity columns are immutable"):
      await run(session, "UPDATE payment_orders SET idempotency_key = 'annan' WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET status = 'approved' WHERE id = :o", o=order)
    async with refused(session, "payment_orders: the instruction can only change while the order is a draft \\(status approved\\)"):
      await run(session, "UPDATE payment_orders SET amount = 900 WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET status = 'submitted', provider = 'open_payments', submitted_at = now() WHERE id = :o", o=order)
    async with refused(session, "payment_orders: a claimed order without a payment id is cancelled only by a person"):
      await run(session, "UPDATE payment_orders SET status = 'cancelled' WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET provider_payment_id = 'bank-1' WHERE id = :o", o=order)
    async with refused(session, "payment_orders: provider_payment_id is written once"):
      await run(session, "UPDATE payment_orders SET provider_payment_id = 'bank-2' WHERE id = :o", o=order)
    async with refused(session, "an order goes back to approved only when the bank holds no payment for it"):
      await run(session, "UPDATE payment_orders SET status = 'approved' WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET status = 'executed' WHERE id = :o", o=order)
    async with refused(session, "payment_orders: status executed cannot move to cancelled"):
      await run(session, "UPDATE payment_orders SET status = 'cancelled' WHERE id = :o", o=order)

  async def test_a_create_starts_only_on_a_claimed_order_and_ends_with_the_banks_answer(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_orders", "enforce_payment_order_lifecycle")
    order = await insert_tax_order(session, s, status="approved")
    async with refused(session, "a create starts only on a claimed order the bank holds nothing for"):
      await run(session, "UPDATE payment_orders SET create_started_at = now(), status = 'approved', provider_error_code = 'x' WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET status = 'submitted', provider = 'open_payments', submitted_at = now() WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET create_started_at = now() WHERE id = :o", o=order)
    async with refused(session, "payment_orders: nothing moves an order while its create is in flight"):
      await run(session, "UPDATE payment_orders SET create_started_at = now() + interval '1 minute' WHERE id = :o", o=order)
    async with refused(session, "payment_orders: a create in flight ends only with what the bank answered"):
      await run(session, "UPDATE payment_orders SET create_started_at = NULL WHERE id = :o", o=order)
    await run(session, "UPDATE payment_orders SET create_started_at = NULL, provider_payment_id = 'bank-1' WHERE id = :o", o=order)

  async def test_an_order_that_reached_a_bank_is_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_orders", "guard_payment_order_delete")
    draft = await insert_tax_order(session, s)
    assert (await session.execute(text("DELETE FROM payment_orders WHERE id = :o"), {"o": draft})).rowcount == 1
    sent = await insert_tax_order(session, s, status="approved")
    await run(session, "UPDATE payment_orders SET status = 'submitted', provider = 'open_payments', submitted_at = now() WHERE id = :o", o=sent)
    async with refused(session, "payment_orders: an order that was sent to a bank is kept \\(status submitted\\)"):
      await run(session, "DELETE FROM payment_orders WHERE id = :o", o=sent)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM payment_orders WHERE id = :o"), {"o": sent})).rowcount == 1

  async def test_order_events_are_append_only_until_their_order_is_gone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_order_events", "guard_payment_order_event_change")
    order = await insert_tax_order(session, s)
    event = await scalar(
      session, "INSERT INTO payment_order_events (company_id, payment_order_id, event_type) VALUES (:c, :o, 'created') RETURNING id", c=s.company_id, o=order
    )
    async with refused(session, "payment_order_events are append-only"):
      await run(session, "UPDATE payment_order_events SET event_type = 'edited' WHERE id = :e", e=event)
    async with refused(session, "payment_order_events are append-only"):
      await run(session, "DELETE FROM payment_order_events WHERE id = :e", e=event)
    await run(session, "DELETE FROM payment_orders WHERE id = :o", o=order)
    assert await scalar(session, "SELECT count(*) FROM payment_order_events WHERE id = :e", e=event) == 0

  async def test_a_batch_keeps_its_totals_and_moves_only_forward(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_order_batches", "enforce_payment_order_batch_lifecycle")
    batch = await insert_order_batch(session, s)
    async with refused(session, "payment_order_batches: identity and totals are immutable"):
      await run(session, "UPDATE payment_order_batches SET total_amount = 2000 WHERE id = :b", b=batch)
    await run(session, "UPDATE payment_order_batches SET provider_batch_id = 'pb-1', status = 'awaiting_signature' WHERE id = :b", b=batch)
    async with refused(session, "payment_order_batches: provider_batch_id is written once"):
      await run(session, "UPDATE payment_order_batches SET provider_batch_id = 'pb-2' WHERE id = :b", b=batch)
    await run(session, "UPDATE payment_order_batches SET status = 'signed' WHERE id = :b", b=batch)
    async with refused(session, "payment_order_batches: status signed cannot move to created"):
      await run(session, "UPDATE payment_order_batches SET status = 'created' WHERE id = :b", b=batch)


async def insert_salary_run(session: AsyncSession, s: Seeded, *, month: int = 6) -> UUID:
  return await scalar(
    session,
    "INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date) VALUES (:c, :u, 2026, :m, '2026-06-25') RETURNING id",
    c=s.company_id,
    u=s.user_id,
    m=month,
  )


async def insert_employee(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    """
    INSERT INTO employees (user_id, company_id, first_name, last_name, personnummer, personnummer_last4, employment_start)
    VALUES (:u, :c, 'Test', 'Person', '199001011234', '1234', '2026-01-01') RETURNING id
    """,
    u=s.user_id,
    c=s.company_id,
  )


async def insert_payment_file(session: AsyncSession, s: Seeded, run_id: UUID, *, version: int = 1, confirmed: bool = False, fmt: str = "pain001") -> None:
  await run(
    session,
    """
    INSERT INTO salary_payment_files (company_id, salary_run_id, user_id, format, filename, content_type, charset, content, sha256, byte_size, payment_date,
                                      employee_count, total_amount, version, previous_not_approved_confirmed)
    VALUES (:c, :r, :u, :f, 'lon.xml', 'application/xml', 'utf-8', '<Document/>', repeat('a', 64), 11, '2026-06-25', 1, 25000, :v, :conf)
    """,
    c=s.company_id,
    r=run_id,
    u=s.user_id,
    f=fmt,
    v=version,
    conf=confirmed,
  )


class TestSalaryPayments:
  async def test_a_salary_order_pays_what_the_run_computed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "payment_orders", "freeze_salary_payment_order")
    run_id = await insert_salary_run(session, s)
    order = await scalar(
      session,
      """
      INSERT INTO payment_orders (company_id, user_id, purpose, amount, requested_execution_date, cash_account_id, debtor_snapshot, payee_type, payee_clearing,
                                  payee_account, payee_name, payee_source, reference_type, reference, idempotency_key, salary_run_id, employee_id)
      VALUES (:c, :u, 'salary', 25000, '2026-06-25', :cash, '{}', 'bank_account', '8327', '1234567', 'Test Person', 'employee', 'message', 'Lön juni', :k, :r, :e)
      RETURNING id
      """,
      c=s.company_id,
      u=s.user_id,
      cash=await insert_cash(session, s),
      k=uuid4().hex,
      r=run_id,
      e=await insert_employee(session, s),
    )
    async with refused(session, "payment_orders: a salary payment pays what the run computed"):
      await run(session, "UPDATE payment_orders SET amount = 26000 WHERE id = :o", o=order)
    async with refused(session, "payment_orders: the salary run and employee of an order never change"):
      await run(session, "UPDATE payment_orders SET salary_run_id = :r WHERE id = :o", r=await insert_salary_run(session, s, month=7), o=order)
    await run(session, "UPDATE payment_orders SET requested_execution_date = '2026-06-24' WHERE id = :o", o=order)

  async def test_a_new_payment_file_version_needs_the_confirmation_and_raises_the_run(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "salary_payment_files", "enforce_salary_payment_file_version")
    await attach(session, "salary_runs", "guard_salary_run_payment_file_version")
    run_id = await insert_salary_run(session, s)
    await insert_payment_file(session, s, run_id)
    async with refused(session, "a new payment file version needs the confirmation that the earlier file was not approved"):
      await insert_payment_file(session, s, run_id, version=2)
    async with refused(session, "version 3 is neither the run's current payment file version 1 nor the next one"):
      await insert_payment_file(session, s, run_id, version=3, confirmed=True)
    await insert_payment_file(session, s, run_id, version=2, confirmed=True)
    assert await scalar(session, "SELECT payment_file_version FROM salary_runs WHERE id = :r", r=run_id) == 2
    async with refused(session, "salary_payment_files: only a pain.001 payment file has versions"):
      await insert_payment_file(session, s, run_id, version=2, fmt="bg_lb")

  async def test_the_run_version_moves_only_through_a_confirmed_file(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "salary_runs", "guard_salary_run_payment_file_version")
    async with refused(session, "salary_runs: a new run starts at payment file version 1"):
      await run(
        session,
        "INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, payment_file_version) VALUES (:c, :u, 2026, 7, '2026-07-25', 2)",
        c=s.company_id,
        u=s.user_id,
      )
    run_id = await insert_salary_run(session, s)
    async with refused(session, "salary_runs: the payment file version changes only by archiving a confirmed new version of the file"):
      await run(session, "UPDATE salary_runs SET payment_file_version = 2 WHERE id = :r", r=run_id)
    await run(session, "SELECT set_config('gnubok.salary_payment_file_version_raise', :r, true)", r=str(run_id))
    await run(session, "UPDATE salary_runs SET payment_file_version = 2 WHERE id = :r", r=run_id)


async def insert_asset(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, "
    + "depreciation_method, bas_asset_account, bas_accumulated_account, bas_expense_account) "
    + "VALUES (:u, :c, 'Maskin', 'machinery', '2026-01-01', 100000, 0, 60, 'linear', '1210', '1219', '7832') RETURNING id",
    u=s.user_id,
    c=s.company_id,
  )


async def insert_component(session: AsyncSession, s: Seeded, asset_id: UUID, *, acquired: str = "2026-01-01", company_id: UUID | None = None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, acquisition_date) "
    + "VALUES (:u, :c, :a, 'Motor', 50000, 60, CAST(CAST(:d AS text) AS date)) RETURNING id",
    u=s.user_id,
    c=company_id or s.company_id,
    a=asset_id,
    d=acquired,
  )


async def insert_adjustment(session: AsyncSession, s: Seeded, asset_id: UUID, component_id: UUID | None, entry_id: UUID) -> UUID:
  return await scalar(
    session,
    "INSERT INTO asset_value_adjustments (user_id, company_id, asset_id, component_id, kind, adjustment_date, fiscal_period_id, amount, "
    + "reason, expense_account, accumulated_account, journal_entry_id) "
    + "VALUES (:u, :c, :a, :k, 'impairment', '2026-06-01', :fp, 1000, 'Nedskrivning', '7730', '1218', :je) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    a=asset_id,
    k=component_id,
    fp=s.fiscal_period_id,
    je=entry_id,
  )


async def insert_schedule(session: AsyncSession, s: Seeded, asset_id: UUID, entry_id: UUID | None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO depreciation_schedules (user_id, company_id, asset_id, fiscal_period_id, planned_depreciation, journal_entry_id, posted_at) "
    + "VALUES (:u, :c, :a, :fp, 1000, :je, CASE WHEN CAST(:je AS uuid) IS NOT NULL THEN now() END) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    a=asset_id,
    fp=s.fiscal_period_id,
    je=entry_id,
  )


class TestAssets:
  async def test_the_depreciation_start_is_fixed_once_something_is_posted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "assets", "enforce_asset_start_after_posting")
    asset = await insert_asset(session, s)
    await run(session, "UPDATE assets SET depreciation_start_date = '2026-02-01' WHERE id = :a", a=asset)
    await insert_schedule(session, s, asset, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "ASSET_CORRECTION_BLOCKED") as r:
      await run(session, "UPDATE assets SET depreciation_start_date = '2026-03-01' WHERE id = :a", a=asset)
    assert r.sqlstate == "PT409"

  async def test_a_component_follows_its_asset_and_freezes_once_on_the_books(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_components", "guard_asset_components")
    asset = await insert_asset(session, s)
    other = await seed_company(session)
    async with refused(session, "Component company does not match its asset"):
      await insert_component(session, s, asset, company_id=other.company_id)
    async with refused(session, "A component cannot be acquired before its asset"):
      await insert_component(session, s, asset, acquired="2025-12-31")
    component = await insert_component(session, s, asset)
    await run(session, "UPDATE asset_components SET cost = 40000 WHERE id = :k", k=component)
    async with refused(session, "A component's identity and trail are immutable"):
      await run(session, "UPDATE asset_components SET asset_id = :a WHERE id = :k", a=await insert_asset(session, s), k=component)
    async with refused(session, "A component is derecognised only by commit_asset_component_replacement and released only by the storno"):
      await run(session, "UPDATE asset_components SET derecognised_at = '2026-06-30' WHERE id = :k", k=component)
    await insert_adjustment(session, s, asset, component, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await run(session, "UPDATE asset_components SET cost = 30000 WHERE id = :k", k=component)
    async with refused(session, "Cannot delete a component that has reached the books"):
      await run(session, "DELETE FROM asset_components WHERE id = :k", k=component)
    await run(session, "UPDATE asset_components SET name = 'Ny motor' WHERE id = :k", k=component)
    await run(session, "UPDATE assets SET disposed_at = '2026-09-30', disposed_proceeds = 0 WHERE id = :a", a=asset)
    async with refused(session, "Cannot add a component to a disposed asset"):
      await insert_component(session, s, asset)

  async def test_an_asset_with_plain_posted_depreciation_is_split_only_by_the_k3_split(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_components", "guard_asset_components")
    asset = await insert_asset(session, s)
    await insert_schedule(session, s, asset, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await insert_component(session, s, asset)
    await run(session, "SELECT set_config('gnubok.asset_component_split', 'on', true)")
    await insert_component(session, s, asset)

  async def test_an_asset_written_down_as_a_whole_takes_no_components_and_an_impaired_one_is_not_derecognised(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_components", "guard_asset_components_impairment")
    whole = await insert_asset(session, s)
    await insert_adjustment(session, s, whole, None, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await insert_component(session, s, whole)
    asset = await insert_asset(session, s)
    component = await insert_component(session, s, asset)
    await insert_adjustment(session, s, asset, component, await insert_posted_journal_entry(session, s, voucher_number=2))
    # As commit_asset_component_replacement derecognises, past guard_asset_components.
    await run(session, "SELECT set_config('gnubok.asset_component_derecognition', 'on', true)")
    async with refused(session, "ASSET_COMPONENT_IMPAIRED"):
      await run(session, "UPDATE asset_components SET derecognised_at = '2026-06-30' WHERE id = :k", k=component)
    clean = await insert_component(session, s, asset)
    voucher = await insert_posted_journal_entry(session, s, voucher_number=3)
    await run(session, "UPDATE asset_components SET derecognised_at = '2026-06-30', derecognition_journal_entry_id = :e WHERE id = :k", e=voucher, k=clean)

  async def test_the_k3_components_column_is_a_projection(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "assets", "guard_asset_components_projection")
    asset = await insert_asset(session, s)
    async with refused(session, "assets.k3_components is a projection of asset_components"):
      await run(session, "UPDATE assets SET k3_components = '[]' WHERE id = :a", a=asset)
    await run(session, "UPDATE assets SET acquisition_cost = 90000 WHERE id = :a", a=asset)
    await insert_component(session, s, asset)
    async with refused(session, "The cost, salvage value and opening of a component asset are the sum of its components"):
      await run(session, "UPDATE assets SET acquisition_cost = 80000 WHERE id = :a", a=asset)
    await run(session, "SELECT set_config('gnubok.asset_components_sync', 'on', true)")
    await run(session, "UPDATE assets SET acquisition_cost = 80000, k3_components = '[]' WHERE id = :a", a=asset)

  async def test_value_adjustments_and_component_splits_of_posted_schedules_are_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_value_adjustments", "guard_asset_value_adjustments")
    await attach(session, "depreciation_schedule_components", "guard_depreciation_schedule_components")
    asset = await insert_asset(session, s)
    component = await insert_component(session, s, asset)
    adjustment = await insert_adjustment(session, s, asset, component, await insert_posted_journal_entry(session, s, voucher_number=1))
    async with refused(session, "A value adjustment is never updated"):
      await run(session, "UPDATE asset_value_adjustments SET reason = 'x' WHERE id = :v", v=adjustment)
    async with refused(session, "Cannot delete a posted value adjustment"):
      await run(session, "DELETE FROM asset_value_adjustments WHERE id = :v", v=adjustment)
    split = "INSERT INTO depreciation_schedule_components (schedule_id, component_id, company_id, amount) VALUES (:s, :k, :c, 1000)"
    unposted = await insert_schedule(session, s, asset, None)
    await run(session, split, s=unposted, k=component, c=s.company_id)
    async with refused(session, "A component split row is never updated"):
      await run(session, "UPDATE depreciation_schedule_components SET amount = 900 WHERE schedule_id = :s", s=unposted)
    assert (await session.execute(text("DELETE FROM depreciation_schedule_components WHERE schedule_id = :s"), {"s": unposted})).rowcount == 1
    booked_asset = await insert_asset(session, s)
    booked_component = await insert_component(session, s, booked_asset)
    posted = await insert_schedule(session, s, booked_asset, await insert_posted_journal_entry(session, s, voucher_number=2))
    await run(session, split, s=posted, k=booked_component, c=s.company_id)
    async with refused(session, "Cannot delete the component split of a posted depreciation schedule"):
      await run(session, "DELETE FROM depreciation_schedule_components WHERE schedule_id = :s", s=posted)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM asset_value_adjustments WHERE id = :v"), {"v": adjustment})).rowcount == 1


async def k3_year(session: AsyncSession, s: Seeded) -> None:
  # seed_fiscal_period_framework gave the year its row when the year was created.
  await run(
    session,
    "UPDATE fiscal_period_frameworks SET framework = 'k3', source = 'company_default' WHERE company_id = :c AND fiscal_period_id = :fp",
    c=s.company_id,
    fp=s.fiscal_period_id,
  )


async def insert_transition(session: AsyncSession, s: Seeded, **columns: object) -> UUID:
  names = ", ".join(["company_id", "fiscal_period_id", *columns])
  values = ", ".join([":c", ":fp", *(f":{k}" for k in columns)])
  return await scalar(session, f"INSERT INTO k3_transitions ({names}) VALUES ({values}) RETURNING id", c=s.company_id, fp=s.fiscal_period_id, **columns)


class TestK3Transitions:
  async def test_fiscal_year_framework_reads_the_year_then_the_company_then_k2(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # Without the row seed_fiscal_period_framework gave the year, the year reads the company.
    await run(session, "DELETE FROM fiscal_period_frameworks WHERE fiscal_period_id = :fp", fp=s.fiscal_period_id)
    framework = "SELECT public.fiscal_year_framework(:c, :fp)"
    assert await scalar(session, framework, c=s.company_id, fp=s.fiscal_period_id) == "k2"
    await run(session, "UPDATE companies SET accounting_framework = 'k3' WHERE id = :c", c=s.company_id)
    assert await scalar(session, framework, c=s.company_id, fp=s.fiscal_period_id) == "k3"
    await run(
      session,
      "INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source) VALUES (:c, :fp, 'k2', 'company_default')",
      c=s.company_id,
      fp=s.fiscal_period_id,
    )
    assert await scalar(session, framework, c=s.company_id, fp=s.fiscal_period_id) == "k2"

  async def test_k3_transition_is_committed_needs_the_stamp_and_a_posted_voucher(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    committed = "SELECT public.k3_transition_is_committed(CAST(:e AS uuid), CAST(CAST(:at AS text) AS timestamptz))"
    posted = await insert_posted_journal_entry(session, s, voucher_number=1)
    draft = await insert_draft_journal_entry(session, s)
    assert await scalar(session, committed, e=None, at=None) is False
    assert await scalar(session, committed, e=None, at="2026-06-01T00:00:00Z") is True
    assert await scalar(session, committed, e=posted, at="2026-06-01T00:00:00Z") is True
    assert await scalar(session, committed, e=draft, at="2026-06-01T00:00:00Z") is False

  async def test_a_transition_is_in_a_k3_year_and_committed_only_by_its_commit(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "k3_transitions", "guard_k3_transitions")
    async with refused(session, "K3_TRANSITION_NOT_K3"):
      await insert_transition(session, s)
    await k3_year(session, s)
    async with refused(session, "A K3 transition is committed only by commit_k3_transition"):
      await insert_transition(session, s, opening_deferred_tax=100)
    transition = await insert_transition(session, s)
    async with refused(session, "A K3 transition is committed only by commit_k3_transition"):
      await run(session, "UPDATE k3_transitions SET committed_at = now() WHERE id = :t", t=transition)
    await run(session, "SELECT set_config('gnubok.k3_transition_commit', 'on', true)")
    await run(session, "UPDATE k3_transitions SET committed_at = now() WHERE id = :t", t=transition)
    await run(session, "SELECT set_config('gnubok.k3_transition_commit', '', true)")
    async with refused(session, "K3_TRANSITION_COMMITTED"):
      await run(session, "UPDATE k3_transitions SET deferred_tax_relief = true WHERE id = :t", t=transition)
    async with refused(session, "K3_TRANSITION_COMMITTED"):
      await run(session, "DELETE FROM k3_transitions WHERE id = :t", t=transition)

  async def test_a_transition_with_splits_is_not_moved_or_deleted_and_split_components_are_frozen(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await k3_year(session, s)
    await attach(session, "k3_transitions", "guard_k3_transitions")
    await attach(session, "asset_components", "guard_transition_split_components")
    transition = await insert_transition(session, s)
    asset = await insert_asset(session, s)
    component = await insert_component(session, s, asset)
    await run(
      session,
      "INSERT INTO asset_transition_splits (asset_id, company_id, transition_id, split_date, carried_accumulated, original_cost, original_salvage, original_opening) VALUES (:a, :c, :t, '2026-07-01', 0, 100000, 0, 0)",
      a=asset,
      c=s.company_id,
      t=transition,
    )
    async with refused(session, "K3_TRANSITION_HAS_SPLITS"):
      await run(session, "DELETE FROM k3_transitions WHERE id = :t", t=transition)
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await run(session, "UPDATE asset_components SET cost = 1 WHERE id = :k", k=component)
    async with refused(session, "ASSET_CORRECTION_BLOCKED"):
      await run(session, "DELETE FROM asset_components WHERE id = :k", k=component)
    await run(session, "UPDATE asset_components SET name = 'Ny' WHERE id = :k", k=component)
    later = await insert_component(session, s, asset, acquired="2026-08-01")
    await run(session, "UPDATE asset_components SET cost = 1 WHERE id = :k", k=later)


class TestDeferredTax:
  async def test_a_deferred_tax_item_is_kept_as_posted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "deferred_tax_items", "guard_deferred_tax_items")
    item = await scalar(
      session,
      "INSERT INTO deferred_tax_items (company_id, fiscal_period_id, journal_entry_id, kind, label, carrying_amount, tax_value, temporary_difference, tax_rate, deferred_tax) "
      + "VALUES (:c, :fp, :e, 'manual', 'Byggnad', 1000, 800, 200, 0.206, 41.2) RETURNING id",
      c=s.company_id,
      fp=s.fiscal_period_id,
      e=await insert_posted_journal_entry(session, s, voucher_number=1),
    )
    async with refused(session, "A deferred tax item is never updated"):
      await run(session, "UPDATE deferred_tax_items SET label = 'x' WHERE id = :i", i=item)
    async with refused(session, "Cannot delete a posted deferred tax item"):
      await run(session, "DELETE FROM deferred_tax_items WHERE id = :i", i=item)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM deferred_tax_items WHERE id = :i"), {"i": item})).rowcount == 1


ROLE_GATED = pytest.mark.xfail(
  strict=True,
  reason="the guard refuses only Supabase's client roles (current_user IN ('anon', 'authenticated', 'service_role')), which Fortknox does not have (PLAN 4.1 step 4; FOLLOWUPS)",
)


CARRY = (Line("1510", debit_amount=1000), Line("3001", credit_amount=1000))


class Carry:
  def __init__(self, s: Seeded, invoice_id: UUID, entry_id: UUID) -> None:
    self.s, self.invoice_id, self.entry_id = s, invoice_id, entry_id


async def insert_carry_entry(
  session: AsyncSession, s: Seeded, voucher_number: int, *, lines: tuple[Line, ...] = CARRY, entry_date: date = date(2026, 12, 31)
) -> UUID:
  return await insert_posted_journal_entry(
    session, s, voucher_number=voucher_number, lines=lines, entry_date=entry_date, source_type="year_end", source_id=s.fiscal_period_id
  )


async def mark_carry(session: AsyncSession, s: Seeded, invoice_id: UUID, entry_id: UUID) -> None:
  await run(
    session,
    "INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id, invoice_id) VALUES (:c, :fp, 'receivable_invoice', :e, :i)",
    c=s.company_id,
    fp=s.fiscal_period_id,
    e=entry_id,
    i=invoice_id,
  )


async def carried_invoice(session: AsyncSession) -> Carry:
  """A sent customer invoice carried unpaid over the 2026 year end (årsomföring): its posted year_end verifikat with the
  151x leg, the receivable_invoice marker and the invoice linked to it."""
  s = await seed_company(session)
  invoice_id = await insert_invoice(session, s, await insert_customer(session, s))
  entry_id = await insert_carry_entry(session, s, 1)
  await mark_carry(session, s, invoice_id, entry_id)
  await run(session, "UPDATE invoices SET journal_entry_id = :e WHERE id = :i", e=entry_id, i=invoice_id)
  return Carry(s, invoice_id, entry_id)


async def storno(session: AsyncSession, c: Carry, voucher_number: int, entry_date: date) -> None:
  reversal = await insert_posted_journal_entry(
    session,
    c.s,
    voucher_number=voucher_number,
    source_type="storno",
    reverses_id=c.entry_id,
    entry_date=entry_date,
    lines=(Line("3001", debit_amount=1000), Line("1510", credit_amount=1000)),
  )
  await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :r WHERE id = :e", r=reversal, e=c.entry_id)


class TestKontantmetodCarry:
  async def test_a_carry_marker_names_a_posted_year_end_verifikat_with_the_invoices_151x_leg(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice = await insert_invoice(session, s, await insert_customer(session, s))
    draft = await insert_draft_journal_entry(session, s, entry_date=date(2026, 12, 31), source_type="year_end")
    await run(session, "UPDATE journal_entries SET source_id = :fp WHERE id = :e", fp=s.fiscal_period_id, e=draft)
    async with refused(session, "kontantmetod per-invoice carry marker requires a posted verifikat \\(status draft\\)"):
      await mark_carry(session, s, invoice, draft)
    early = await insert_carry_entry(session, s, 1, entry_date=date(2026, 12, 30))
    async with refused(session, "kontantmetod per-invoice carry must be dated on the closed period's last day"):
      await mark_carry(session, s, invoice, early)
    no_receivable = await insert_carry_entry(session, s, 2, lines=(Line("1930", debit_amount=1000), Line("3001", credit_amount=1000)))
    async with refused(session, "kontantmetod per-invoice carry of a customer invoice must hold its 151x debit leg"):
      await mark_carry(session, s, invoice, no_receivable)
    carry = await insert_carry_entry(session, s, 3)
    await mark_carry(session, s, invoice, carry)
    second = await insert_carry_entry(session, s, 4)
    async with refused(session, "KONTANTMETOD_CARRY_ALREADY_LIVE"):
      await mark_carry(session, s, invoice, second)
    await run(session, "UPDATE invoices SET journal_entry_id = :e WHERE id = :i", e=carry, i=invoice)
    other = await insert_invoice(session, s, await insert_customer(session, s))
    await run(
      session, "UPDATE invoices SET journal_entry_id = :e WHERE id = :i", e=await insert_posted_journal_entry(session, s, voucher_number=5, lines=SALE), i=other
    )
    async with refused(session, "kontantmetod per-invoice carry: the invoice is already linked to verifikat"):
      await mark_carry(session, s, other, second)

  async def test_a_carry_marker_is_anchored_to_the_companys_year_end_and_carries_an_invoice_of_the_closed_year(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    invoice = await insert_invoice(session, s, await insert_customer(session, s))
    not_year_end = await insert_posted_journal_entry(session, s, voucher_number=1, lines=CARRY, entry_date=date(2026, 12, 31))
    async with refused(session, "kontantmetod cut-off marker must reference a year_end journal entry in the same company, anchored to the closed period"):
      await mark_carry(session, s, invoice, not_year_end)
    carry = await insert_carry_entry(session, s, 2)
    elsewhere = await seed_company(session)
    foreign = await insert_invoice(session, elsewhere, await insert_customer(session, elsewhere))
    async with refused(session, "kontantmetod per-invoice carry must reference an invoice in the same company"):
      await mark_carry(session, s, foreign, carry)
    next_year = await insert_invoice(session, s, await insert_customer(session, s), status="draft")
    await run(session, "UPDATE invoices SET invoice_date = '2027-01-05', due_date = '2027-02-05' WHERE id = :i", i=next_year)
    async with refused(session, "kontantmetod per-invoice carry: the invoice is dated 2027-01-05, after the closed period ending 2026-12-31"):
      await mark_carry(session, s, next_year, carry)
    await mark_carry(session, s, invoice, carry)

  async def test_a_supplier_invoice_carry_holds_its_244x_leg_and_its_own_registration_link(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    mark = "INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id, supplier_invoice_id) VALUES (:c, :fp, 'payable_invoice', :e, :i)"
    purchase = (Line("5410", debit_amount=1000), Line("2440", credit_amount=1000))
    invoice = await insert_supplier_invoice(session, s)
    no_payable = await insert_carry_entry(session, s, 1, lines=(Line("5410", debit_amount=1000), Line("1930", credit_amount=1000)))
    async with refused(session, "kontantmetod per-invoice carry of a supplier invoice must hold its 244x credit leg"):
      await run(session, mark, c=s.company_id, fp=s.fiscal_period_id, e=no_payable, i=invoice)
    credit_note = await insert_supplier_invoice(session, s, is_credit_note=True, status="credited")
    async with refused(session, "kontantmetod per-invoice carry of a supplier invoice must hold its 244x debit leg"):
      await run(session, mark, c=s.company_id, fp=s.fiscal_period_id, e=await insert_carry_entry(session, s, 2, lines=purchase), i=credit_note)
    registered = await insert_supplier_invoice(
      session, s, registration_journal_entry_id=await insert_posted_journal_entry(session, s, voucher_number=3, lines=purchase)
    )
    carry = await insert_carry_entry(session, s, 4, lines=purchase)
    async with refused(session, "kontantmetod per-invoice carry: the invoice is already linked to verifikat"):
      await run(session, mark, c=s.company_id, fp=s.fiscal_period_id, e=carry, i=registered)
    await run(session, mark, c=s.company_id, fp=s.fiscal_period_id, e=carry, i=invoice)
    assert await scalar(session, "SELECT count(*) FROM kontantmetod_cutoff_entries WHERE supplier_invoice_id = :i", i=invoice) == 1

  @ROLE_GATED
  async def test_a_vandning_marker_is_retired(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    carry = await insert_carry_entry(session, s, 1)
    async with refused(session, "kontantmetod vändning markers are retired: the year-end cut-off is carried per invoice"):
      await run(
        session,
        "INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, 'receivable_reversal', :e)",
        c=s.company_id,
        fp=s.fiscal_period_id,
        e=carry,
      )

  async def test_the_live_carry_is_the_posted_linked_one(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    live = "SELECT journal_entry_id, entry_date FROM public.kontantmetod_live_carry(:i, NULL)"
    assert await rows(session, live, i=c.invoice_id) == [(c.entry_id, date(2026, 12, 31))]
    await run(session, "ALTER TABLE invoices DISABLE TRIGGER USER")
    await run(session, "UPDATE invoices SET journal_entry_id = NULL WHERE id = :i", i=c.invoice_id)
    await run(session, "ALTER TABLE invoices ENABLE TRIGGER USER")
    assert await rows(session, live, i=c.invoice_id) == []

  async def test_a_carried_invoice_is_paid_after_the_year_end_and_never_as_a_cash_payment(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await attach(session, "invoice_payments", "guard_kontantmetod_carried_payment_row")
    pay = "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source) VALUES (:u, :c, :i, :d, 400, 'SEK', 'manual')"
    async with refused(session, "KONTANTMETOD_CARRIED_PAYMENT_BEFORE_CUTOFF"):
      await run(session, pay, u=c.s.user_id, c=c.s.company_id, i=c.invoice_id, d=date(2026, 12, 31))
    await run(session, pay, u=c.s.user_id, c=c.s.company_id, i=c.invoice_id, d=date(2027, 1, 10))
    await attach(session, "journal_entries", "guard_kontantmetod_carried_cash_entry")
    async with refused(session, "KONTANTMETOD_CARRIED_INVOICE_CASH_ENTRY"):
      await insert_posted_journal_entry(session, c.s, voucher_number=2, source_type="invoice_cash_payment", source_id=c.invoice_id)
    uncarried = await insert_invoice(session, c.s, await insert_customer(session, c.s))
    await insert_posted_journal_entry(session, c.s, voucher_number=3, source_type="invoice_cash_payment", source_id=uncarried)

  async def test_the_carry_link_holds_and_the_carry_is_not_deleted(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await attach(session, "invoices", "guard_kontantmetod_carry_link")
    async with refused(session, "KONTANTMETOD_CARRY_LINK_LOCKED"):
      await run(session, "UPDATE invoices SET journal_entry_id = NULL WHERE id = :i", i=c.invoice_id)
    await attach(session, "journal_entries", "guard_kontantmetod_carry_delete")
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    async with refused(session, "KONTANTMETOD_CARRY_DELETE_REFUSED"):
      await run(session, "DELETE FROM journal_entries WHERE id = :e", e=c.entry_id)

  async def test_a_carry_is_stornoed_on_its_own_date_and_that_releases_the_link(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await attach(session, "journal_entries", "kontantmetod_carry_on_reversal")
    async with refused(session, "CUTOFF_CARRY_REVERSAL_DATE"):
      await storno(session, c, 2, date(2026, 12, 30))
    await storno(session, c, 3, date(2026, 12, 31))
    assert await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :i", i=c.invoice_id) is None

  async def test_a_carry_with_a_later_payment_is_not_stornoed(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await run(
      session,
      "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source) VALUES (:u, :c, :i, '2027-01-10', 400, 'SEK', 'manual')",
      u=c.s.user_id,
      c=c.s.company_id,
      i=c.invoice_id,
    )
    await attach(session, "journal_entries", "kontantmetod_carry_on_reversal")
    async with refused(session, "KONTANTMETOD_CARRY_HAS_SETTLEMENTS"):
      await storno(session, c, 2, date(2026, 12, 31))

  async def test_a_restored_carry_links_its_invoice_again(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await attach(session, "journal_entries", "kontantmetod_carry_on_reversal", "kontantmetod_carry_on_restore")
    await storno(session, c, 2, date(2026, 12, 31))
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "UPDATE journal_entries SET status = 'posted', reversed_by_id = NULL WHERE id = :e", e=c.entry_id)
    assert await scalar(session, "SELECT journal_entry_id FROM invoices WHERE id = :i", i=c.invoice_id) == c.entry_id

  async def test_a_carry_whose_invoice_was_paid_meanwhile_is_not_restored(self, session: AsyncSession) -> None:
    c = await carried_invoice(session)
    await attach(session, "journal_entries", "kontantmetod_carry_on_reversal", "kontantmetod_carry_on_restore")
    await storno(session, c, 2, date(2026, 12, 31))
    await run(
      session,
      "INSERT INTO invoice_payments (user_id, company_id, invoice_id, payment_date, amount, currency, source) VALUES (:u, :c, :i, '2026-12-15', 400, 'SEK', 'manual')",
      u=c.s.user_id,
      c=c.s.company_id,
      i=c.invoice_id,
    )
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    async with refused(session, "KONTANTMETOD_CARRY_RESTORE_REFUSED"):
      await run(session, "UPDATE journal_entries SET status = 'posted', reversed_by_id = NULL WHERE id = :e", e=c.entry_id)


async def insert_doc(session: AsyncSession, s: Seeded) -> UUID:
  doc_id = uuid4()
  await run(
    session,
    "INSERT INTO document_attachments (id, user_id, company_id, storage_path, file_name, sha256_hash) VALUES (:id, :u, :c, :p, 'bilaga.pdf', :h)",
    id=doc_id,
    u=s.user_id,
    c=s.company_id,
    p=f"{s.company_id}/{doc_id}.pdf",
    h=f"hash-{doc_id}",
  )
  return doc_id


async def insert_supplier_invoice(session: AsyncSession, s: Seeded, **columns: object) -> UUID:
  supplier = await scalar(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, 'Lev AB') RETURNING id", u=s.user_id, c=s.company_id)
  arrival = await scalar(session, "SELECT coalesce(max(arrival_number), 0) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
  names = ", ".join(["user_id", "company_id", "supplier_id", "arrival_number", "invoice_date", "due_date", *columns])
  values = ", ".join([":u", ":c", ":sup", ":n", "'2026-06-01'", "'2026-07-01'", *(f":{k}" for k in columns)])
  return await scalar(
    session, f"INSERT INTO supplier_invoices ({names}) VALUES ({values}) RETURNING id", u=s.user_id, c=s.company_id, sup=supplier, n=arrival, **columns
  )


class TestInvoices:
  async def test_an_invoice_number_is_unique_by_its_value(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    await attach(session, "invoices", "trg_invoices_number_value_unique")
    first = await insert_invoice(session, s, customer)
    number = await scalar(session, "SELECT invoice_number FROM invoices WHERE id = :i", i=first)
    second = await insert_invoice(session, s, customer)
    await run(session, "UPDATE invoices SET invoice_number = '1001' WHERE id = :i", i=first)
    async with refused(session, "INVOICE_NUMBER_TAKEN") as r:
      await run(session, "UPDATE invoices SET invoice_number = '01001' WHERE id = :i", i=second)
    assert r.sqlstate == "23505"
    await run(session, "UPDATE invoices SET invoice_number = :n WHERE id = :i", n=number, i=second)

  async def test_the_written_off_status_moves_only_through_a_customer_loss(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    await attach(session, "invoices", "guard_invoice_written_off_status")
    async with refused(session, "INVOICE_WRITTEN_OFF_STATUS_LOCKED: an invoice is written off only by a recorded customer loss"):
      await insert_invoice(session, s, customer, status="written_off")
    invoice = await insert_invoice(session, s, customer)
    async with refused(session, "INVOICE_WRITTEN_OFF_STATUS_LOCKED: the written-off status changes only through a recorded customer loss or its storno"):
      await run(session, "UPDATE invoices SET status = 'written_off' WHERE id = :i", i=invoice)
    await run(session, "SELECT set_config('gnubok.customer_loss_status', 'true', true)")
    await run(session, "UPDATE invoices SET status = 'written_off' WHERE id = :i", i=invoice)

  async def test_write_offs_are_append_only(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "invoice_write_offs", "invoice_write_offs_immutable")
    invoice = await insert_invoice(session, s, await insert_customer(session, s))
    write_off = await scalar(
      session,
      "INSERT INTO invoice_write_offs (id, company_id, invoice_id, kind, entry_date, amount, net_amount, vat_amount, reason, journal_entry_id) "
      + "VALUES (gen_random_uuid(), :c, :i, 'doubtful', '2026-12-31', 1000, 1000, 0, 'Konkurs', :e) RETURNING id",
      c=s.company_id,
      i=invoice,
      e=await insert_posted_journal_entry(session, s, voucher_number=1),
    )
    async with refused(session, "invoice_write_offs is append-only"):
      await run(session, "UPDATE invoice_write_offs SET reason = 'x' WHERE id = :w", w=write_off)
    async with refused(session, "invoice_write_offs is append-only"):
      await run(session, "DELETE FROM invoice_write_offs WHERE id = :w", w=write_off)

  async def test_the_ore_rounding_is_frozen_when_the_invoice_leaves_draft(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session, "INSERT INTO company_settings (company_id, user_id, entity_type, ore_rounding) VALUES (:c, :u, 'aktiebolag', false)", c=s.company_id, u=s.user_id
    )
    await attach(session, "invoices", "invoices_freeze_ore_rounding")
    customer = await insert_customer(session, s)
    draft = await insert_invoice(session, s, customer, status="draft")
    assert await scalar(session, "SELECT ore_rounding FROM invoices WHERE id = :i", i=draft) is None
    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :i", i=draft)
    assert await scalar(session, "SELECT ore_rounding FROM invoices WHERE id = :i", i=draft) is False
    await run(session, "UPDATE invoices SET ore_rounding = true WHERE id = :i", i=draft)
    assert await scalar(session, "SELECT ore_rounding FROM invoices WHERE id = :i", i=draft) is False

  async def test_a_draft_takes_the_customers_active_autogiro_payer_number(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "invoices", "invoices_sync_autogiro_payer_number")
    customer = await insert_customer(session, s)
    await run(
      session,
      "INSERT INTO autogiro_mandates (company_id, customer_id, payer_number, status, source) VALUES (:c, :cu, '5566778899', 'active', 'manual')",
      c=s.company_id,
      cu=customer,
    )
    draft = await insert_invoice(session, s, customer, status="draft")
    assert await scalar(session, "SELECT autogiro_payer_number FROM invoices WHERE id = :i", i=draft) == "5566778899"
    imported = await insert_invoice(session, s, customer)
    assert await scalar(session, "SELECT autogiro_payer_number FROM invoices WHERE id = :i", i=imported) is None
    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :i", i=draft)
    await run(session, "UPDATE invoices SET autogiro_payer_number = NULL WHERE id = :i", i=draft)
    assert await scalar(session, "SELECT autogiro_payer_number FROM invoices WHERE id = :i", i=draft) == "5566778899"

  async def test_attachments_are_fixed_once_the_invoice_is_issued(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "invoice_attachments", "guard_invoice_attachment")
    customer = await insert_customer(session, s)
    draft = await insert_invoice(session, s, customer, status="draft")
    link = "INSERT INTO invoice_attachments (company_id, invoice_id, document_id) VALUES (:c, :i, :d)"
    other = await seed_company(session)
    async with refused(session, "invoice attachment document/company mismatch"):
      await run(session, link, c=s.company_id, i=draft, d=await insert_doc(session, other))
    doc = await insert_doc(session, s)
    await run(session, link, c=s.company_id, i=draft, d=doc)
    async with refused(session, "invoice attachments are never rewritten"):
      await run(session, "UPDATE invoice_attachments SET document_id = :d WHERE invoice_id = :i", d=await insert_doc(session, s), i=draft)
    await run(session, "UPDATE invoices SET status = 'sent' WHERE id = :i", i=draft)
    async with refused(session, "retention: an issued or emailed invoice keeps the files it was sent with"):
      await run(session, "DELETE FROM invoice_attachments WHERE invoice_id = :i", i=draft)
    async with refused(session, "invoice attachments are fixed once the invoice is issued or emailed"):
      await run(session, link, c=s.company_id, i=draft, d=await insert_doc(session, s))

  async def test_an_underlag_link_names_the_companys_invoice_and_document(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "invoice_underlag", "guard_invoice_underlag")
    invoice = await insert_invoice(session, s, await insert_customer(session, s))
    link = "INSERT INTO invoice_underlag (company_id, invoice_id, document_id) VALUES (:c, :i, :d)"
    other = await seed_company(session)
    async with refused(session, "invoice underlag invoice/company mismatch"):
      await run(session, link, c=other.company_id, i=invoice, d=await insert_doc(session, other))
    async with refused(session, "invoice underlag document/company mismatch"):
      await run(session, link, c=s.company_id, i=invoice, d=await insert_doc(session, other))
    await run(session, link, c=s.company_id, i=invoice, d=await insert_doc(session, s))
    async with refused(session, "invoice underlag links are never rewritten"):
      await run(session, "UPDATE invoice_underlag SET document_id = :d WHERE invoice_id = :i", d=await insert_doc(session, s), i=invoice)


class TestLockedVouchers:
  @pytest.mark.parametrize(("source_type", "message"), [("customer_loss", "CUSTOMER_LOSS_VOUCHER_LOCKED"), ("counterparty_setoff", "SETOFF_VOUCHER_LOCKED")])
  async def test_the_voucher_is_not_redated_or_corrected_in_place(self, session: AsyncSession, source_type: str, message: str) -> None:
    s = await seed_company(session)
    table_trigger = "guard_customer_loss_voucher" if source_type == "customer_loss" else "guard_counterparty_setoff_voucher"
    await attach(session, "journal_entries", f"{table_trigger}_date")
    await attach(session, "journal_entry_lines", f"{table_trigger}_lines")
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, source_type=source_type, source_id=uuid4())
    manual = await insert_posted_journal_entry(session, s, voucher_number=2)
    await run(session, "SELECT set_config('gnubok.allow_metadata_rattelse', 'true', true)")
    async with refused(session, f"{message}: a .* voucher keeps its date; reverse it instead"):
      await run(session, "UPDATE journal_entries SET entry_date = '2026-06-02' WHERE id = :e", e=entry)
    await run(session, "SELECT set_config('gnubok.allow_line_rattelse', 'true', true)")
    async with refused(session, f"{message}: a .* voucher is not corrected in place; reverse it instead"):
      await insert_lines(session, entry, (Line("1930", debit_amount=1), Line("3001", credit_amount=1)))
    await insert_lines(session, manual, (Line("1930", debit_amount=1), Line("3001", credit_amount=1)))


class TestSupplierInvoices:
  async def test_an_issued_self_billing_invoice_keeps_its_identity_and_is_not_deleted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    # Issued as self-billed when written (guard_self_billing_identity refuses turning an invoice into one); its number
    # comes from the series (assign_self_billing_number) the company settings hold.
    await run(session, "INSERT INTO company_settings (company_id, user_id) VALUES (:c, :u) ON CONFLICT (company_id) DO NOTHING", c=s.company_id, u=s.user_id)
    billed = await insert_supplier_invoice(
      session,
      s,
      is_self_billed=True,
      self_billing_agreement_ref="Avtal 1",
      self_billing_snapshot="{}",
      document_id=await insert_doc(session, s),
    )
    await attach(session, "supplier_invoices", "guard_self_billing_identity")
    plain = await insert_supplier_invoice(session, s)
    await run(session, "UPDATE supplier_invoices SET supplier_invoice_number = 'X1' WHERE id = :i", i=plain)
    async with refused(session, "SI_SELF_BILL_IMMUTABLE: the number, agreement and parties of an issued self-billing invoice cannot change"):
      await run(session, "UPDATE supplier_invoices SET is_self_billed = true WHERE id = :i", i=plain)
    async with refused(session, "SI_SELF_BILL_IMMUTABLE: the number, agreement and parties of an issued self-billing invoice cannot change"):
      await run(session, "UPDATE supplier_invoices SET self_billing_number = 2 WHERE id = :i", i=billed)
    async with refused(session, "SI_SELF_BILL_IMMUTABLE: an issued self-billing invoice cannot be deleted"):
      await run(session, "DELETE FROM supplier_invoices WHERE id = :i", i=billed)
    await run(session, "UPDATE supplier_invoices SET due_date = '2026-07-15' WHERE id = :i", i=billed)

  async def test_the_app_role_writes_the_attest_marker(self, session: AsyncSession) -> None:
    """The guard refuses Supabase's client roles (authenticated, anon); Fortknox connects as one trusted role, so the
    attest service's write passes (FOLLOWUPS: the role gate has no Fortknox counterpart)."""
    s = await seed_company(session)
    await attach(session, "supplier_invoices", "guard_supplier_invoice_attest_marker_insert", "guard_supplier_invoice_attest_marker_update")
    invoice = await insert_supplier_invoice(session, s)
    await run(session, "UPDATE supplier_invoices SET approved_at = now(), approved_by = :u WHERE id = :i", u=s.user_id, i=invoice)
    assert await scalar(session, "SELECT approved_by FROM supplier_invoices WHERE id = :i", i=invoice) == s.user_id

  async def test_an_invoice_inherits_its_suppliers_auto_debit(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "supplier_invoices", "inherit_supplier_auto_debit")
    invoice = await insert_supplier_invoice(session, s)
    supplier = await scalar(session, "SELECT supplier_id FROM supplier_invoices WHERE id = :i", i=invoice)
    assert await scalar(session, "SELECT auto_debit FROM supplier_invoices WHERE id = :i", i=invoice) is False
    await run(session, "UPDATE suppliers SET auto_debit = true WHERE id = :s", s=supplier)
    arrival = await scalar(session, "SELECT max(arrival_number) + 1 FROM supplier_invoices WHERE company_id = :c", c=s.company_id)
    second = await scalar(
      session,
      "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, invoice_date, due_date) VALUES (:u, :c, :s, :n, '2026-06-01', '2026-07-01') RETURNING id",
      u=s.user_id,
      c=s.company_id,
      s=supplier,
      n=arrival,
    )
    assert await scalar(session, "SELECT auto_debit FROM supplier_invoices WHERE id = :i", i=second) is True


class TestEventLog:
  async def test_event_data_keeps_identifiers_codes_and_dates_and_drops_free_text(self, session: AsyncSession) -> None:
    data = {
      "invoice_id": "8d6a0f8e-3f4e-4b7e-9a0f-0c7e2d1b5a11",
      "status": "sent",
      "account_number": "1930",
      "account": "Bank",
      "date": "2026-06-01",
      "birth_date": "1990-01-01",
      "customer_name": "Anna Andersson",
      "amount": 1250.5,
      "lines": [{"vat_code": "MP1", "description": "Konsulttimmar"}],
      "bad key!": "x",
    }

    cleaned = await scalar(session, "SELECT public.event_data_without_personal_details(CAST(:d AS jsonb))", d=json.dumps(data))
    assert cleaned == {
      "invoice_id": "8d6a0f8e-3f4e-4b7e-9a0f-0c7e2d1b5a11",
      "status": "sent",
      "account_number": "1930",
      "account": None,
      "date": "2026-06-01",
      "birth_date": None,
      "customer_name": None,
      "amount": 1250.5,
      "lines": [{"vat_code": "MP1", "description": None}],
    }

  async def test_an_event_row_changes_only_by_removing_its_personal_details(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "event_log", "event_log_append_only")
    event = await scalar(
      session,
      "INSERT INTO event_log (user_id, company_id, event_type, data) VALUES (:u, :c, 'invoice.sent', '{\"status\": \"sent\", \"customer_name\": \"Anna\"}') RETURNING sequence",
      u=s.user_id,
      c=s.company_id,
    )
    async with refused(session, "event_log rows cannot be modified; the one change allowed is setting personal_details_removed_at"):
      await run(session, "UPDATE event_log SET event_type = 'x' WHERE sequence = :e", e=event)
    async with refused(session, "event_log rows cannot be modified"):
      await run(session, "UPDATE event_log SET personal_details_removed_at = now(), event_type = 'x' WHERE sequence = :e", e=event)
    await run(session, "UPDATE event_log SET personal_details_removed_at = now() WHERE sequence = :e", e=event)
    assert await scalar(session, "SELECT data FROM event_log WHERE sequence = :e", e=event) == {"status": "sent", "customer_name": None}


async def insert_event(session: AsyncSession, s: Seeded, event_type: str, created: str) -> UUID:
  return await scalar(
    session,
    "INSERT INTO event_outbox (company_id, event_type, payload, created_at) VALUES (:c, :t, '{}', CAST(CAST(:at AS text) AS timestamptz)) RETURNING id",
    c=s.company_id,
    t=event_type,
    at=created,
  )


class TestOperatorReads:
  async def test_the_outbox_counts_group_deliveries_by_hour_consumer_and_type(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    first = await insert_event(session, s, "invoice.sent", "2026-06-01T10:05:00Z")
    second = await insert_event(session, s, "invoice.sent", "2026-06-01T10:40:00Z")
    deliver = "INSERT INTO event_deliveries (outbox_id, consumer_id, status, attempts, inline_result, done_at, last_error) VALUES (:o, 'audit', :st, :a, :r, CAST(CAST(:done AS text) AS timestamptz), :err)"
    await run(session, deliver, o=first, st="done", a=1, r="ok", done="2026-06-01T10:05:01Z", err=None)
    await run(session, deliver, o=second, st="dead", a=5, r="failed", done=None, err="boom")
    shadow = await rows(
      session,
      "SELECT consumer_id, event_type, enqueued, inline_ok, inline_failed, done, dead, max_attempts FROM public.event_outbox_shadow_counts('2026-06-01T00:00:00Z', '2026-06-02T00:00:00Z')",
    )
    assert shadow == [("audit", "invoice.sent", 2, 1, 1, 1, 1, 5)]
    deferred = await insert_event(session, s, "invoice.paid", "2026-06-01T11:00:00Z")
    await run(session, deliver, o=deferred, st="done", a=2, r="deferred", done="2026-06-01T11:00:30Z", err=None)
    asynchronous = await rows(
      session,
      "SELECT event_type, enqueued, processed, retried, latency_max_seconds FROM public.event_outbox_async_counts('2026-06-01T00:00:00Z', '2026-06-02T00:00:00Z')",
    )
    assert [(t, n, p, r, float(lat)) for t, n, p, r, lat in asynchronous] == [("invoice.paid", 1, 1, 1, 30.0)]

  async def test_the_ledger_days_lock_key_is_one_per_company(self, session: AsyncSession) -> None:
    company = uuid4()
    key = "SELECT public.ledger_account_days_lock_key(:c)"
    assert await scalar(session, key, c=company) == await scalar(
      session, "SELECT hashtextextended('ledger_account_days:' || CAST(:c AS text), 0)", c=str(company)
    )
    assert await scalar(session, key, c=company) != await scalar(session, key, c=uuid4())

  async def test_ledger_days_drift_names_the_days_the_summaries_disagree_with_the_journal(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    drift = "SELECT account_number, stored_debit, journal_debit, stored_credit, journal_credit FROM public.ledger_account_days_drift(:c) WHERE journal_entry_id IS NULL"
    assert await rows(session, drift, c=s.company_id) == []
    await insert_posted_journal_entry(session, s, voucher_number=1)
    # ledger_days_on_entries keeps the summaries with the journal; drift shows once a summary row is lost or wrong.
    assert await rows(session, drift, c=s.company_id) == []
    await run(session, "DELETE FROM ledger_account_days WHERE company_id = :c AND account_number = '1930'", c=s.company_id)
    await run(session, "UPDATE ledger_account_days SET credit = 900, net_credit = 900 WHERE company_id = :c AND account_number = '3001'", c=s.company_id)
    assert await rows(session, drift, c=s.company_id) == [("1930", None, 1000, None, 0), ("3001", 0, 0, 900, 1000)]


async def insert_partner_client(session: AsyncSession, slug: str) -> None:
  await run(
    session,
    "INSERT INTO oauth_partner_clients (slug, name, host, path) VALUES (:s, 'Partner', 'partner.example.se', '/oauth/callback')",
    s=slug,
  )


class TestOauthPartnerSecrets:
  async def test_a_new_secret_is_issued_and_the_old_ones_expire_after_the_overlap(self, session: AsyncSession) -> None:
    slug = f"partner_{uuid4().hex[:8]}"
    issue = "SELECT client_id, client_secret, client_secret_expires_at, previous_secrets_expire_at FROM public.issue_oauth_partner_client_secret(:s, CAST(CAST(:o AS text) AS interval))"
    async with refused(session, "issue_oauth_partner_client_secret: no active partner client has the slug"):
      await rows(session, issue, s=slug, o="7 days")
    await insert_partner_client(session, slug)
    async with refused(session, "issue_oauth_partner_client_secret: the overlap must be between 0 and 30 days"):
      await rows(session, issue, s=slug, o="31 days")
    [(client_id, secret, expires, previous)] = await rows(session, issue, s=slug, o="7 days")
    assert (client_id, expires, previous) == (slug, 0, None)
    assert secret.startswith("accounted_cs_") and len(secret) == len("accounted_cs_") + 64
    stored = await scalar(session, "SELECT secret_hash FROM oauth_partner_client_secrets WHERE slug = :s", s=slug)
    assert stored == await scalar(session, "SELECT encode(sha256(convert_to(:v, 'UTF8')), 'hex')", v=secret)
    [(_c, _s, _e, previous)] = await rows(session, issue, s=slug, o="0 days")
    assert previous is not None
    assert await scalar(session, "SELECT count(*) FROM oauth_partner_client_secrets WHERE slug = :s AND expires_at IS NULL", s=slug) == 1


class TestBanking:
  async def test_a_connections_aggregator_never_changes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "bank_connections", "bank_connections_aggregator_immutable")
    connection = await scalar(session, "INSERT INTO bank_connections (user_id, company_id) VALUES (:u, :c) RETURNING id", u=s.user_id, c=s.company_id)
    current = await scalar(session, "SELECT aggregator FROM bank_connections WHERE id = :b", b=connection)
    other = "open_payments" if current != "open_payments" else "enable_banking"
    async with refused(session, "BANK_CONNECTION_AGGREGATOR_IMMUTABLE"):
      await run(session, "UPDATE bank_connections SET aggregator = :a WHERE id = :b", a=other, b=connection)
    await run(session, "UPDATE bank_connections SET aggregator = :a WHERE id = :b", a=current, b=connection)

  async def test_a_bank_row_is_booked_by_one_posted_verifikat(self, session: AsyncSession) -> None:

    s = await seed_company(session)
    await attach(session, "journal_entries", "guard_bank_row_single_booking")
    tx = await insert_transaction(session, s.company_id, s.user_id)
    paid_out = (Line("5410", debit_amount=100), Line("1930", credit_amount=100))
    await insert_posted_bank_journal_entry(session, s, transaction_id=tx, voucher_number=1, lines=paid_out)
    async with refused(session, "BANK_ROW_ALREADY_BOOKED") as r:
      await insert_posted_bank_journal_entry(session, s, transaction_id=tx, voucher_number=2, lines=paid_out)
    assert r.sqlstate == "PT409"
    other = await insert_transaction(session, s.company_id, s.user_id)
    await insert_posted_bank_journal_entry(session, s, transaction_id=other, voucher_number=3, lines=paid_out)


class TestDocuments:
  async def test_a_users_document_path_is_in_its_companys_folder(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "document_attachments", "guard_document_storage_path")
    insert = "INSERT INTO document_attachments (user_id, company_id, storage_path, file_name, sha256_hash) VALUES (:u, :c, :p, 'kvitto.pdf', md5(:p))"
    await run(session, insert, u=s.user_id, c=s.company_id, p="anywhere/kvitto.pdf")
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "storage_path must be a file of the document's own company") as r:
        await run(session, insert, u=s.user_id, c=s.company_id, p=f"documents/{uuid4()}/kvitto.pdf")
      assert r.sqlstate == "42501"
      async with refused(session, "storage_path must be a file of the document's own company"):
        await run(session, insert, u=s.user_id, c=s.company_id, p=f"documents/{s.company_id}/../x.pdf")
      await run(session, insert, u=s.user_id, c=s.company_id, p=f"documents/{s.company_id}/kvitto.pdf")

  async def test_a_users_reconciliation_attachment_is_in_the_documents_bucket_of_its_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "account_reconciliation_attachments", "guard_reconciliation_attachment_storage_path")
    insert = (
      "INSERT INTO account_reconciliation_attachments (company_id, account_key, through_date, file_name, mime_type, size_bytes, storage_bucket, storage_path, sha256, uploaded_by) "
      + "VALUES (:c, 'manual:1930', '2026-06-30', 'kontoutdrag.pdf', 'application/pdf', 10, :b, :p, repeat('a', 64), :u)"
    )
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "storage_path must be a file in the company's own folder of the documents bucket"):
        await run(session, insert, c=s.company_id, b="other", p=f"documents/{s.company_id}/k.pdf", u=s.user_id)
      async with refused(session, "storage_path must be a file in the company's own folder of the documents bucket"):
        await run(session, insert, c=s.company_id, b="documents", p=f"documents/{uuid4()}/k.pdf", u=s.user_id)
      await run(session, insert, c=s.company_id, b="documents", p=f"documents/{s.company_id}/k.pdf", u=s.user_id)
    await run(session, insert, c=s.company_id, b="other", p="worker/k.pdf", u=s.user_id)


class TestCollections:
  async def test_a_collected_payments_source_is_locked(self, session: AsyncSession) -> None:

    s = await seed_company(session)
    await attach(session, "invoice_payments", "guard_collected_payment_source")
    invoice = await insert_invoice(session, s, await insert_customer(session, s))
    payment = await insert_payment(session, s, invoice)
    async with refused(session, "COLLECTED_PAYMENT_SOURCE_LOCKED"):
      await run(session, "UPDATE invoice_payments SET source = 'collections' WHERE id = :p", p=payment)
    await run(session, "SELECT set_config('gnubok.collections_rebook', 'true', true)")
    await run(session, "UPDATE invoice_payments SET source = 'collections' WHERE id = :p", p=payment)

  async def test_a_connection_ends_only_without_open_obligations_and_is_never_reopened(self, session: AsyncSession) -> None:

    c = await collections(session)
    await attach(session, "collection_connections", "collection_connections_lifecycle")
    assert await rows(session, "SELECT * FROM public.collection_obligation_counts(:c)", c=c.s.company_id) == [(1, 0, 0)]
    async with refused(session, "COLLECTIONS_DISCONNECT_BLOCKED: 1 open cases, 0 unbooked collected payments, 0 unbooked settlements"):
      await run(session, "UPDATE collection_connections SET state = 'disconnected', ended_at = now() WHERE id = :n", n=c.connection_id)
    async with refused(session, "A collections connection keeps its company and route"):
      await run(session, "UPDATE collection_connections SET route = 'other' WHERE id = :n", n=c.connection_id)
    other = await seed_company(session)
    idle = await insert_connection(session, other)
    await run(session, "UPDATE collection_connections SET state = 'disconnected', ended_at = now() WHERE id = :n", n=idle)
    async with refused(session, "An ended collections connection cannot be reopened"):
      await run(session, "UPDATE collection_connections SET state = 'active', ended_at = NULL WHERE id = :n", n=idle)


class TestSystemOnlyWrites:
  @pytest.mark.parametrize(
    ("operation", "trigger", "message"),
    [
      ("collections_daily_batch", "guard_collections_batch_insert", "COLLECTION_BATCH_SYSTEM_ONLY"),
      ("reminder_daily_batch", "guard_reminder_batch_insert", "REMINDER_BATCH_SYSTEM_ONLY"),
    ],
  )
  async def test_a_daily_batch_is_staged_by_the_system_not_a_member(self, session: AsyncSession, operation: str, trigger: str, message: str) -> None:
    s = await seed_company(session)
    await attach(session, "pending_operations", trigger)
    stage = (
      "INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data) " + "VALUES (:u, :c, :t, 'Daglig batch', '{}', '{}')"
    )
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, message) as r:
        await run(session, stage, u=s.user_id, c=s.company_id, t=operation)
      assert r.sqlstate == "42501"
    await run(session, stage, u=s.user_id, c=s.company_id, t=operation)

  async def test_automatic_reminders_are_switched_on_by_the_system_only(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "company_settings", "company_settings_guard_reminders_automatic")
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, entity_type, send_invoice_reminders) VALUES (:c, :u, 'aktiebolag', true)",
      c=s.company_id,
      u=s.user_id,
    )
    stamp = "UPDATE company_settings SET reminders_automatic_at = now(), reminders_automatic_by = :u WHERE company_id = :c"
    async with as_user(session, s.user_id, s.company_id):
      await run(session, stamp, u=s.user_id, c=s.company_id)
    assert await scalar(session, "SELECT reminders_automatic_at FROM company_settings WHERE company_id = :c", c=s.company_id) is None
    await run(session, stamp, u=s.user_id, c=s.company_id)
    assert await scalar(session, "SELECT reminders_automatic_by FROM company_settings WHERE company_id = :c", c=s.company_id) == s.user_id
    await run(session, "UPDATE company_settings SET send_invoice_reminders = false WHERE company_id = :c", c=s.company_id)
    assert await scalar(session, "SELECT reminders_automatic_by FROM company_settings WHERE company_id = :c", c=s.company_id) is None

  @ROLE_GATED
  async def test_voucher_sequences_are_written_only_by_the_numbering_functions(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "voucher_sequences", "voucher_sequences_written_by_numbering_functions")
    async with refused(session, "VOUCHER_SEQUENCE_GUARDED"):
      await run(
        session,
        "INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :fp, 'A', 5)",
        u=s.user_id,
        c=s.company_id,
        fp=s.fiscal_period_id,
      )

  @ROLE_GATED
  async def test_a_new_fiscal_period_starts_open(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "fiscal_periods", "guard_state_close_lock")
    async with refused(session, "FISCAL_PERIOD_STATE_GUARDED: a new fiscal period starts open"):
      await insert_fiscal_period(session, s.user_id, s.company_id, is_closed=True, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")

  @ROLE_GATED
  async def test_the_attest_marker_is_not_written_by_a_client(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "supplier_invoices", "guard_supplier_invoice_attest_marker_update")
    invoice = await insert_supplier_invoice(session, s)
    async with refused(session, "Attesten sätts bara när fakturan attesteras"):
      await run(session, "UPDATE supplier_invoices SET approved_at = now(), approved_by = :u WHERE id = :i", u=s.user_id, i=invoice)

  async def test_the_trusted_role_writes_sequences_and_period_state(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "voucher_sequences", "voucher_sequences_written_by_numbering_functions")
    await attach(session, "fiscal_periods", "guard_state_close_lock")
    await run(
      session,
      "INSERT INTO voucher_sequences (user_id, company_id, fiscal_period_id, voucher_series, last_number) VALUES (:u, :c, :fp, 'A', 5)",
      u=s.user_id,
      c=s.company_id,
      fp=s.fiscal_period_id,
    )
    await run(session, "UPDATE fiscal_periods SET locked_at = now() WHERE id = :fp", fp=s.fiscal_period_id)


class TestInventoryCounts:
  async def test_a_count_is_signed_before_it_is_booked_and_then_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "inventory_counts", "inventory_counts_guard")
    await attach(session, "inventory_count_rows", "inventory_count_rows_guard")
    count = await scalar(
      session,
      "INSERT INTO inventory_counts (company_id, user_id, fiscal_period_id, balance_date, count_date) VALUES (:c, :u, :fp, '2026-12-31', '2026-12-31') RETURNING id",
      c=s.company_id,
      u=s.user_id,
      fp=s.fiscal_period_id,
    )
    row = "INSERT INTO inventory_count_rows (company_id, inventory_count_id, position, description, quantity, unit_cost, value) VALUES (:c, :k, :p, 'Skruv', 10, 2, 20)"
    other = await seed_company(session)
    async with refused(session, "INVENTORY_COUNT_NOT_FOUND: the row belongs to a count of another company"):
      await run(session, row, c=other.company_id, k=count, p=1)
    await run(session, row, c=s.company_id, k=count, p=1)
    async with refused(session, "INVENTORY_COUNT_NOT_SIGNED: a count is signed before it is booked"):
      await run(session, "UPDATE inventory_counts SET status = 'booked', booked_at = now() WHERE id = :k", k=count)
    await run(session, "UPDATE inventory_counts SET status = 'signed', signer_name = 'Anna', signed_at = now() WHERE id = :k", k=count)
    async with refused(session, "INVENTORY_COUNT_LOCKED: the rows of a signed inventory count never change"):
      await run(session, row, c=s.company_id, k=count, p=2)
    async with refused(session, "INVENTORY_COUNT_LOCKED: a signed inventory count only gets booked"):
      await run(session, "UPDATE inventory_counts SET note = 'x' WHERE id = :k", k=count)
    async with refused(session, "INVENTORY_COUNT_LOCKED: a signed inventory count is kept"):
      await run(session, "DELETE FROM inventory_counts WHERE id = :k", k=count)
    await run(session, "UPDATE inventory_counts SET status = 'booked', booked_at = now() WHERE id = :k", k=count)
    async with refused(session, "INVENTORY_COUNT_LOCKED: a booked inventory count never changes"):
      await run(session, "UPDATE inventory_counts SET note = 'x' WHERE id = :k", k=count)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    assert (await session.execute(text("DELETE FROM inventory_counts WHERE id = :k"), {"k": count})).rowcount == 1


async def insert_verified_user(session: AsyncSession, email: str, *, verified: bool = True) -> UUID:
  user_id = uuid4()
  await run(
    session,
    "INSERT INTO users (id, auth0_sub, email, email_verified) VALUES (:id, :sub, :e, :v)",
    id=user_id,
    sub=f"auth0|{user_id}",
    e=email,
    v=verified,
  )
  return user_id


async def byra_brand(session: AsyncSession) -> tuple[UUID, UUID]:
  owner = await insert_user(session)
  team = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=owner)
  brand = await scalar(
    session,
    "INSERT INTO brands (team_id, domain, app_name, brand_color, support_email) VALUES (:t, :d, 'Byrån', '#112233', 'hej@byran.se') RETURNING id",
    t=team,
    d=f"b{uuid4().hex[:10]}.byran.se",
  )
  return team, brand


class TestByraTeamJoin:
  async def test_a_confirmed_allowlisted_person_joins_the_byra_team_with_the_best_role(self, session: AsyncSession) -> None:
    team, brand = await byra_brand(session)
    email = f"anna-{uuid4().hex[:6]}@byran.se"
    user = await insert_verified_user(session, email.upper())
    allow = "INSERT INTO brand_signup_allowlist (brand_id, email, team_role) VALUES (:b, :e, :r)"
    await run(session, allow, b=brand, e=email, r="member")
    await run(session, "SELECT public.join_byra_teams_for_user(:u)", u=user)
    assert await rows(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user) == [("member",)]
    await run(session, "UPDATE brand_signup_allowlist SET team_role = 'owner' WHERE brand_id = :b AND email = :e", b=brand, e=email)
    await run(session, "SELECT public.join_byra_teams_for_user(:u)", u=user)
    assert await rows(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user) == [("member",)]

  async def test_an_unconfirmed_address_joins_nothing(self, session: AsyncSession) -> None:
    team, brand = await byra_brand(session)
    email = f"bo-{uuid4().hex[:6]}@byran.se"
    user = await insert_verified_user(session, email, verified=False)
    await run(session, "INSERT INTO brand_signup_allowlist (brand_id, email, team_role) VALUES (:b, :e, 'admin')", b=brand, e=email)
    await run(session, "SELECT public.join_byra_teams_for_user(:u)", u=user)
    assert await rows(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user) == []

  async def test_a_role_given_to_an_existing_account_joins_it(self, session: AsyncSession) -> None:
    team, brand = await byra_brand(session)
    await attach(session, "brand_signup_allowlist", "brand_signup_allowlist_join_team")
    email = f"cia-{uuid4().hex[:6]}@byran.se"
    user = await insert_verified_user(session, email)
    await run(session, "INSERT INTO brand_signup_allowlist (brand_id, email) VALUES (:b, :e)", b=brand, e=email)
    assert await rows(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user) == []
    await run(session, "UPDATE brand_signup_allowlist SET team_role = 'admin' WHERE brand_id = :b AND email = :e", b=brand, e=email)
    assert await rows(session, "SELECT role FROM team_members WHERE team_id = :t AND user_id = :u", t=team, u=user) == [("admin",)]


async def insert_dimension(session: AsyncSession, s: Seeded, number: int = 6) -> UUID:
  return await scalar(session, "INSERT INTO dimensions (company_id, sie_dim_no, name) VALUES (:c, :n, 'Projekt') RETURNING id", c=s.company_id, n=number)


class TestReplacedFunctions:
  async def test_a_dimension_and_a_value_a_budget_uses_are_not_deleted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    dimension = await insert_dimension(session, s)
    value = await scalar(
      session,
      "INSERT INTO dimension_values (company_id, dimension_id, code, name) VALUES (:c, :d, 'P1', 'Projekt 1') RETURNING id",
      c=s.company_id,
      d=dimension,
    )
    budget = await insert_budget(session, s)
    line = await insert_budget_line(session, s, budget, "2026-03-01")
    await run(session, "UPDATE budget_lines SET dimensions = '{\"6\": \"P1\"}' WHERE id = :l", l=line)
    async with refused(session, 'Värdet "P1" används i budgeten "Budget 2026" och kan inte tas bort: arkivera det istället.'):
      await run(session, "DELETE FROM dimension_values WHERE id = :v", v=value)
    async with refused(session, 'Dimensionen 6 \\(Projekt\\) används i budgeten "Budget 2026" och kan inte tas bort: avaktivera den istället.'):
      await run(session, "DELETE FROM dimensions WHERE id = :d", d=dimension)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "DELETE FROM dimension_values WHERE id = :v", v=value)

  async def test_an_unknown_staged_operation_is_terminal_and_its_number_is_frozen(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    stage = "INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data, status) VALUES (:u, :c, 'create_voucher', 'Verifikat', '{}', '{}', :st) RETURNING id"
    pending = await scalar(session, stage, u=s.user_id, c=s.company_id, st="pending")
    async with refused(session, "pending_operations.operation_number is frozen after insert"):
      await run(session, "UPDATE pending_operations SET operation_number = coalesce(operation_number, 0) + 100 WHERE id = :p", p=pending)
    await run(session, "UPDATE pending_operations SET status = 'unknown' WHERE id = :p", p=pending)
    async with refused(session, "is in terminal state unknown and cannot be modified"):
      await run(session, "UPDATE pending_operations SET title = 'Annat' WHERE id = :p", p=pending)
    async with refused(session, "is in terminal state unknown and cannot be deleted"):
      await run(session, "DELETE FROM pending_operations WHERE id = :p", p=pending)

  async def test_an_undone_import_asks_for_the_next_years_opening_balances(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    entry = await insert_posted_journal_entry(session, s, voucher_number=1, source_type="import")
    batch = await scalar(session, "SELECT import_batch_id FROM journal_entries WHERE id = :e", e=entry)
    await run(
      session,
      "UPDATE sie_imports SET fiscal_period_id = :fp, job_kind = 'import', job_state = 'completed', job_phase = 'finalize' WHERE id = :b",
      fp=s.fiscal_period_id,
      b=batch,
    )
    next_year = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await run(session, "UPDATE sie_imports SET job_state = 'undone', job_phase = 'undo' WHERE id = :b", b=batch)
    warnings = await scalar(session, "SELECT job_result -> 'warnings' FROM sie_imports WHERE id = :b", b=batch)
    assert warnings == [
      "Ingående balanser för 2027 räknades fram från föregående räkenskapsår, som nu har ångrats. Lägg in ingående balanser för året eller läs in föregående år igen."
    ]
    assert await scalar(session, "SELECT opening_balance_review_reason FROM fiscal_periods WHERE id = :fp", fp=next_year) == "undo"

  async def test_an_observation_on_a_cash_account_takes_no_company_lock(self, session: AsyncSession) -> None:
    """The balance reference is an observation key at the pin (cash_account_observation_keys): writing it leaves the
    company row unlocked, while a configuration change locks it (lock_cash_account_company), which shows as a new xmax."""
    s = await seed_company(session)
    await run(session, "ALTER TABLE cash_accounts DISABLE TRIGGER bank_configuration_writer_guard")
    cash = await insert_cash(session, s)
    await run(session, "ALTER TABLE cash_accounts ENABLE TRIGGER bank_configuration_writer_guard")
    lock = "SELECT xmax::text FROM companies WHERE id = :c"
    before = await scalar(session, lock, c=s.company_id)
    async with session.begin_nested():
      await run(session, "UPDATE cash_accounts SET balance = 10, balance_reference = CAST(:r AS jsonb) WHERE id = :a", r='{"ref": 1}', a=cash)
      assert await scalar(session, lock, c=s.company_id) == before
    async with session.begin_nested():
      await run(session, "UPDATE cash_accounts SET is_primary = true WHERE id = :a", a=cash)
      assert await scalar(session, lock, c=s.company_id) != before

  async def test_a_revoked_session_is_claimed_in_its_aggregators_namespace(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session,
      "INSERT INTO bank_session_revocations (provider, session_id, outcome, claim_token, lease_until, attempts) VALUES ('openpayments', 'sess-1', 'pending', gen_random_uuid(), now(), 1)",
    )
    connect = "INSERT INTO bank_connections (user_id, company_id, aggregator, session_id, status) VALUES (:u, :c, :a, 'sess-1', 'active')"
    async with refused(session, "BANK_SESSION_REVOCATION_STARTED"):
      await run(session, connect, u=s.user_id, c=s.company_id, a="open_payments")
    await run(session, connect, u=s.user_id, c=s.company_id, a="enable_banking")

  async def test_an_unbound_bank_row_settles_on_the_one_enabled_bank_account(self, session: AsyncSession) -> None:

    s = await seed_company(session)
    await run(
      session,
      "INSERT INTO cash_accounts (company_id, ledger_account, currency, kind, source, enabled) VALUES (:c, '1940', 'SEK', 'bank', 'manual', true), (:c, '2890', 'SEK', 'card', 'manual', true)",
      c=s.company_id,
    )
    tx = await insert_transaction(session, s.company_id, s.user_id)
    await run(session, "UPDATE transactions SET cash_account_id = NULL WHERE id = :t", t=tx)
    assert await scalar(session, "SELECT public.bank_anchor_settlement_account(:c, NULL, 'SEK')", c=s.company_id) == "1940"
    await insert_posted_bank_journal_entry(
      session, s, transaction_id=tx, voucher_number=1, lines=(Line("5410", debit_amount=100), Line("1940", credit_amount=100))
    )

  async def test_a_row_named_only_by_a_booking_context_keeps_its_settlement_account(self, session: AsyncSession) -> None:

    s = await seed_company(session)
    tx = await insert_transaction(session, s.company_id, s.user_id)
    await insert_posted_journal_entry(
      session,
      s,
      voucher_number=1,
      lines=(Line("5410", debit_amount=100), Line("1930", credit_amount=100)),
      bank_booking_context=await booking_context(session, s, tx),
    )
    other = await scalar(
      session,
      "INSERT INTO cash_accounts (company_id, ledger_account, currency, kind, source, enabled) VALUES (:c, '1941', 'SEK', 'bank', 'manual', true) RETURNING id",
      c=s.company_id,
    )
    async with refused(session, "BANK_ANCHOR_SETTLEMENT_CHANGED"):
      await run(session, "UPDATE transactions SET cash_account_id = :a WHERE id = :t", a=other, t=tx)
    free = await insert_transaction(session, s.company_id, s.user_id)
    await run(session, "UPDATE transactions SET cash_account_id = :a WHERE id = :t", a=other, t=free)

  async def test_a_tenant_moves_a_sending_domain_only_along_a_recorded_migration_reset(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    replacement = await insert_company(session, s.user_id, name="Nya AB")
    await insert_company_member(session, replacement, s.user_id)
    domain = await scalar(
      session, "INSERT INTO company_sending_domains (company_id, domain) VALUES (:c, :d) RETURNING id", c=s.company_id, d=f"m{uuid4().hex[:8]}.se"
    )
    move = "UPDATE company_sending_domains SET company_id = :r WHERE id = :d"
    async with as_user(session, s.user_id, s.company_id):
      async with refused(session, "company_sending_domains"):
        await run(session, move, r=replacement, d=domain)
    await run(
      session,
      "INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts) VALUES (:s, :r, 'Ny import från förra systemet', '{}', '{}')",
      s=s.company_id,
      r=replacement,
    )
    async with as_user(session, s.user_id, s.company_id):
      await run(session, move, r=replacement, d=domain)
    assert await scalar(session, "SELECT company_id FROM company_sending_domains WHERE id = :d", d=domain) == replacement

  async def test_a_lock_date_moves_back_during_an_import_but_not_forward(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, entity_type, bookkeeping_locked_through) VALUES (:c, :u, 'aktiebolag', '2026-03-31')",
      c=s.company_id,
      u=s.user_id,
    )
    held = await scalar(
      session,
      "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id, job_kind, job_state, job_phase) VALUES (:c, :u, 'a.se', md5(random()::text), 4, 'pending', :fp, 'import', 'running', 'vouchers') RETURNING id",
      c=s.company_id,
      u=s.user_id,
      fp=s.fiscal_period_id,
    )
    await run(session, "UPDATE fiscal_periods SET import_hold = :h WHERE id = :fp", h=held, fp=s.fiscal_period_id)
    async with refused(session, "SIE_IMPORT_HOLD: importen måste slutföras innan bokföringen låses"):
      await run(session, "UPDATE company_settings SET bookkeeping_locked_through = '2026-04-30' WHERE company_id = :c", c=s.company_id)
    await run(session, "UPDATE company_settings SET bookkeeping_locked_through = '2026-02-28' WHERE company_id = :c", c=s.company_id)
    await run(session, "UPDATE company_settings SET bookkeeping_locked_through = NULL WHERE company_id = :c", c=s.company_id)

  async def test_a_quote_is_invoiced_in_parts_up_to_its_subtotal(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    quote = await insert_invoice(session, s, customer, document_type="quote", status="draft")
    await run(session, "UPDATE invoices SET subtotal = 1000 WHERE id = :q", q=quote)

    async def part(subtotal: int) -> UUID:
      invoice = await insert_invoice(session, s, customer, status="draft", total=subtotal)
      await run(session, "UPDATE invoices SET subtotal = :st, converted_from_id = :q WHERE id = :i", st=subtotal, q=quote, i=invoice)
      return invoice

    await part(600)
    async with refused(session, "INVOICE_QUOTE_PART_OUT_OF_RANGE"):
      await part(500)
    await part(400)
    async with refused(session, "INVOICE_QUOTE_ALREADY_INVOICED"):
      await part(1)


class TestPortedDeltas:
  async def test_a_completed_import_still_in_place_blocks_the_reset(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await run(
      session,
      "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_period_id, job_kind, job_state, job_phase) VALUES (:c, :u, 'a.se', md5(random()::text), 4, 'completed', :fp, 'import', 'completed', 'finalize')",
      c=s.company_id,
      u=s.user_id,
      fp=s.fiscal_period_id,
    )
    snapshot = await fiscal_year_reset_snapshot(session, s.company_id, s.fiscal_period_id)
    assert snapshot["blockers"] == [{"code": "sie_import_in_place"}]
    await insert_posted_journal_entry(session, s, voucher_number=1, source_type="import")
    snapshot = await fiscal_year_reset_snapshot(session, s.company_id, s.fiscal_period_id)
    assert snapshot["blockers"] == [{"code": "retained_import_history"}]

  async def test_enqueue_marks_a_due_company_without_candidates_idle(self, session: AsyncSession) -> None:
    async def work(company_id: UUID, **columns: object) -> None:
      sets = ", ".join(f"{k} = :{k}" for k in columns)
      await run(
        session,
        "INSERT INTO invoice_completion_work (company_id, user_id, provider, account_key, next_page, next_attempt_at) VALUES (:c, :u, 'fortnox', 'acct', 1, now() - interval '1 minute')",
        c=company_id,
        u=s.user_id,
      )
      if sets:
        await run(session, f"UPDATE invoice_completion_work SET {sets} WHERE company_id = :c", c=company_id, **columns)

    s = await seed_company(session)
    idle = s.company_id
    busy = await insert_company(session, s.user_id, name="Busy AB")
    leased = await insert_company(session, s.user_id, name="Leased AB")
    await work(idle)
    await work(busy)
    await work(leased, lease_until=None)
    await run(session, "UPDATE invoice_completion_work SET lease_until = now() + interval '3 minutes' WHERE company_id = :c", c=leased)
    other = Seeded(s.user_id, busy, await insert_fiscal_period(session, s.user_id, busy))
    await insert_invoice(session, other, await insert_customer(session, other))
    await queue.enqueue_invoice_completion_work(session)
    marks = "SELECT idle_until IS NOT NULL, idle_since IS NOT NULL FROM invoice_completion_work WHERE company_id = :c"
    assert await rows(session, marks, c=idle) == [(True, True)]
    assert await rows(session, marks, c=busy) == [(False, False)]
    assert await rows(session, marks, c=leased) == [(False, False)]
    assert (
      await scalar(
        session,
        "SELECT idle_until <= clock_timestamp() + interval '24 hours' AND idle_since < now() FROM invoice_completion_work WHERE company_id = :c",
        c=idle,
      )
      is True
    )
