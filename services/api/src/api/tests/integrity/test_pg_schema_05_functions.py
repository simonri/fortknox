# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The SQL functions revision 0010_platform_schema_05 keeps, and the Python ports whose SQL changed at the pin.

The chunk's trigger functions (guards, append-only trails, derived state) stay in SQL with the helpers they and
operators call. Their triggers are platform.schema.06's rows, so each case attaches the head trigger
(docs/port/schema/accounted_public_schema.sql) inside the test's transaction when the database does not have it yet,
as test_pg_schema_04_functions does. A guard is tested on its refused and its allowed path; a trigger that derives
state (a number, a note, a history row, a projection) on the path where it acts and the one where it leaves the row
alone. The helpers no trigger calls (share_register_state, salary_run_payable_amounts, the two prune functions) are
called directly. Expected values are those of Accounted's pg tests of the same objects (bolaget-registers,
share-register-setup, signing-requests, salary-correction-pays-difference, payment-orders-salary, building-tax-plan,
asset-components, pos-sales, event-outbox, prune-delivery-events); those files stay their owner chunks' case ports.
The four replaced functions are exercised on their existing triggers, on the lines the pin changed. Guards gated on
Supabase's client roles (stamp_sie_undone_at) pass Fortknox's single role, so their refusals are strict xfail
(DECISIONS 2026-11-30).
"""

import re
from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest
from api.common.db import sanctioned
from api.companies.create_company import sync_team_to_company
from api.tests.fixtures.pg import (
  Line,
  Seeded,
  as_user,
  insert_cash_account,
  insert_company,
  insert_company_member,
  insert_document,
  insert_draft_journal_entry,
  insert_fiscal_period,
  insert_posted_bank_journal_entry,
  insert_posted_journal_entry,
  insert_transaction,
  insert_user,
  refused,
  scalar,
  seed_company,
)
from api.tests.integrity.test_pg_schema_03_functions import attach, insert_connection, run
from api.tests.integrity.test_pg_schema_04_functions import rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SALE = (Line("1510", debit_amount=1000), Line("3001", credit_amount=1000))

KEPT = [
  "ledger_days_apply_lines",
  "ledger_days_on_company_insert",
  "ledger_days_on_entries",
  "ledger_days_on_entry_delete",
  "ledger_days_on_lines",
  "ledger_line_tags",
  "ledger_tagset_days_drift",
  "link_party_on_role_write",
  "normalize_org_number",
  "oauth_partner_client_secrets_guard",
  "org_number_key",
  "owner_loans_guard",
  "parties_share_register_guard",
  "parties_share_register_note",
  "party_person_private_history_append_only",
  "party_person_private_keep_replaced",
  "pause_agent_identity",
  "pos_sales_days_freeze_booked",
  "prune_delivery_events",
  "prune_event_outbox",
  "record_collection_connection_event",
  "refuse_batch_item_for_invoice_in_payment",
  "refuse_payment_order_truncate",
  "refuse_salary_payment_file_in_bank_payment",
  "resume_agent_identity",
  "retain_sie_undo_reversal",
  "salary_run_paid_by_bank",
  "salary_run_payable_amounts",
  "salary_run_recall_guard_bank_payments",
  "seed_fiscal_period_framework",
  "seed_trial_capability_grants",
  "service_account_is_active",
  "service_account_key_refusal",
  "service_accounts_agent_identity",
  "service_accounts_guard",
  "service_accounts_revoke_keys",
  "set_asset_tax_plan_applies_from",
  "settle_payment_order_on_supplier_payment",
  "share_classes_note_change",
  "share_register_events_append_only",
  "share_register_events_number",
  "share_register_events_validate",
  "share_register_replay",
  "share_register_settings_setup",
  "share_register_settings_setup_note",
  "share_register_state",
  "shareholder_contributions_guard",
  "signing_in_sandbox_teardown",
  "signing_private_consistency",
  "signing_request_signers_guard",
  "signing_requests_guard",
  "signing_signer_audit",
  "signing_signer_consistency",
  "signing_signer_private_guard",
  "stamp_journal_entry_verified_principal",
  "stamp_reminders_enabled_at",
  "stamp_sie_undone_at",
  "suggestion_log_append_only",
  "sync_asset_components_projection",
  "sync_company_name_from_settings",
  "sync_company_suggestion_decision",
  "sync_fiscal_period_frameworks_on_form_change",
  "sync_team_member_to_companies",
  "team_member_managers_all_companies",
  "transactions_link_basis_follows_link",
  "transactions_link_basis_note_stamp",
  "transactions_own_booking_clears_method",
  "unsettle_payment_order_on_supplier_payment_delete",
]
NOT_IN_SQL = [
  "ledger_located_entries",
  "ledger_period_account_days",
  "ledger_period_dimension_days",
  "ledger_tagset_days_pending",
  "ledger_tagset_days_ready",
  "ledger_tagset_days_unfolded",
  "link_business_events_to_draft",
  "load_invoice_completion_candidates",
  "merge_customers",
  "ore_settlement_residual",
  "package_open_obligations",
  "party_org_key",
  "payment_order_payee_check",
  "payment_order_payee_key",
  "pre_request_statement_timeout",
  "provider_migration_progress",
  "provider_migration_stale_year_skips",
  "resolve_link_basis",
  "result_closing_account",
  "save_invoice_completion_page",
  "service_account_actor_is_admin",
  "sie_import_prior_activity",
  "sie_job_progress",
  "sie_write_lock_refusal",
  "skip_provider_migration_resource",
  "stop_sie_import_job",
  "supplier_invoice_attest_ruling",
  "supplier_invoice_operation_pattern",
  "supplier_invoice_operation_unfit",
  "supplier_invoice_pre_attest_groups",
  "supplier_invoice_settlement_line",
  "supplier_invoice_voucher_books_purchase",
  "support_reset_company_for_migration",
  "sync_team_to_company",
  "upsert_budget_lines",
]


class TestTheChunksFunctions:
  @pytest.mark.parametrize("name", KEPT)
  async def test_is_kept_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 1

  @pytest.mark.parametrize("name", NOT_IN_SQL)
  async def test_is_not_in_sql(self, session: AsyncSession, name: str) -> None:
    assert await scalar(session, "SELECT count(*) FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace", n=name) == 0

  async def test_the_share_register_range_type_is_created(self, session: AsyncSession) -> None:
    assert await scalar(session, "SELECT typtype::text FROM pg_type WHERE typname = 'share_register_range' AND typnamespace = 'public'::regnamespace") == "c"


class TestOrgNumbers:
  @pytest.mark.parametrize(
    ("raw", "key"),
    [
      ("556012-5790", "5560125790"),
      (" 556012 5790 ", "5560125790"),
      ("165560125790", "5560125790"),
      ("19850101-1234", "8501011234"),
      ("850101+1234", "8501011234"),
      ("215560125790", None),
      ("55601257", None),
      ("SE556012579001", None),
      (None, None),
    ],
  )
  async def test_org_number_key(self, session: AsyncSession, raw: str | None, key: str | None) -> None:
    assert await scalar(session, "SELECT public.org_number_key(:r)", r=raw) == key

  @pytest.mark.parametrize(
    ("raw", "normalized"),
    [("556012-5790", "5560125790"), ("556012+5790", "5560125790"), ("16556012-5790", "5560125790"), ("556012-5791", None), ("215560125790", None)],
  )
  async def test_normalize_org_number_reads_the_key_and_checks_luhn(self, session: AsyncSession, raw: str, normalized: str | None) -> None:
    assert await scalar(session, "SELECT public.normalize_org_number(:r)", r=raw) == normalized


async def insert_customer(
  session: AsyncSession, s: Seeded, *, customer_type: str = "swedish_business", org: str | None = "556012-5790", party: UUID | None = None
) -> UUID:
  return await scalar(
    session,
    "INSERT INTO customers (user_id, company_id, name, customer_type, country, org_number, party_id) VALUES (:u, :c, 'Kund AB', :t, 'SE', :o, :p) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    t=customer_type,
    o=org,
    p=party,
  )


async def party_of(session: AsyncSession, table: str, row: UUID) -> tuple:
  return (
    (await session.execute(text(f"SELECT p.org_number, p.kind FROM {table} r JOIN parties p ON p.id = r.party_id WHERE r.id = :r"), {"r": row})).one()._tuple()
  )


class TestPartyLink:
  async def test_a_card_turned_private_person_takes_the_org_number_off_its_party(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    assert await party_of(session, "customers", customer) == ("5560125790", "company")
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL WHERE id = :c", c=customer)
    assert await party_of(session, "customers", customer) == (None, "person")

  async def test_the_org_number_stays_while_a_business_card_or_a_supplier_uses_the_party(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    customer = await insert_customer(session, s)
    party = await scalar(session, "SELECT party_id FROM customers WHERE id = :c", c=customer)
    await insert_customer(session, s, party=party)
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL WHERE id = :c", c=customer)
    assert await party_of(session, "customers", customer) == ("5560125790", "company")

    t = await seed_company(session)
    sold_to = await insert_customer(session, t)
    shared = await scalar(session, "SELECT party_id FROM customers WHERE id = :c", c=sold_to)
    await run(
      session,
      "INSERT INTO suppliers (user_id, company_id, name, supplier_type, country, party_id) VALUES (:u, :c, 'Kund AB', 'swedish_business', 'SE', :p)",
      u=t.user_id,
      c=t.company_id,
      p=shared,
    )
    await run(session, "UPDATE customers SET customer_type = 'individual', org_number = NULL WHERE id = :c", c=sold_to)
    assert await party_of(session, "customers", sold_to) == ("5560125790", "company")


class TestTrialGrants:
  async def test_a_new_company_gets_collections_and_signing_on_trial(self, session: AsyncSession) -> None:
    u = await insert_user(session)
    company = await insert_company(session, u)
    keys = {r[0] for r in await rows(session, "SELECT capability_key FROM capability_grants WHERE company_id = :c AND source = 'trial'", c=company)}
    assert {"multi_user", "collections", "signing"} <= keys


async def insert_team_member(session: AsyncSession, team: UUID, user: UUID, *, role: str = "member", all_companies: bool = True) -> UUID:
  return await scalar(
    session,
    "INSERT INTO team_members (team_id, user_id, role, all_companies) VALUES (:t, :u, :r, :a) RETURNING id",
    t=team,
    u=user,
    r=role,
    a=all_companies,
  )


async def team_company(session: AsyncSession) -> tuple[UUID, UUID, UUID]:
  owner = await insert_user(session)
  team = await scalar(session, "INSERT INTO teams (name, created_by, kind) VALUES ('Byrå', :u, 'byra') RETURNING id", u=owner)
  company = await insert_company(session, owner, team_id=team)
  return owner, team, company


async def member_role(session: AsyncSession, company: UUID, user: UUID) -> str | None:
  return await scalar(session, "SELECT role FROM company_members WHERE company_id = :c AND user_id = :u", c=company, u=user)


class TestTeams:
  async def test_a_member_limited_to_chosen_companies_is_not_synced_to_the_teams_companies(self, session: AsyncSession) -> None:
    _owner, team, company = await team_company(session)
    everywhere, chosen = await insert_user(session), await insert_user(session)
    await insert_team_member(session, team, everywhere)
    await insert_team_member(session, team, chosen, all_companies=False)
    assert await member_role(session, company, everywhere) == "member"
    assert await member_role(session, company, chosen) is None

  async def test_a_manager_works_on_all_companies(self, session: AsyncSession) -> None:
    _owner, team, _company = await team_company(session)
    await attach(session, "team_members", "team_member_managers_all_companies")
    user = await insert_user(session)
    member = await insert_team_member(session, team, user, all_companies=False)
    await run(session, "UPDATE team_members SET role = 'admin' WHERE id = :m", m=member)
    assert await scalar(session, "SELECT all_companies FROM team_members WHERE id = :m", m=member) is True
    async with refused(session, "team_members_managers_all_companies"):
      await insert_team_member(session, team, await insert_user(session), role="admin", all_companies=False)

  async def test_sync_team_to_company_leaves_out_members_limited_to_chosen_companies(self, session: AsyncSession) -> None:
    owner, team, _company = await team_company(session)
    everywhere, chosen = await insert_user(session), await insert_user(session)
    await insert_team_member(session, team, everywhere, role="admin")
    await insert_team_member(session, team, chosen, all_companies=False)
    company = await insert_company(session, owner)
    await sync_team_to_company(session, company, team)
    assert await member_role(session, company, everywhere) == "admin"
    assert await member_role(session, company, chosen) is None


class TestCompanySettings:
  async def test_the_settings_name_is_the_companys_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "company_settings", "company_settings_sync_company_name")
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, entity_type, company_name) VALUES (:c, :u, 'aktiebolag', 'Nytt Namn AB')",
      c=s.company_id,
      u=s.user_id,
    )
    assert await scalar(session, "SELECT name FROM companies WHERE id = :c", c=s.company_id) == "Nytt Namn AB"
    await run(session, "UPDATE company_settings SET company_name = '  ' WHERE company_id = :c", c=s.company_id)
    assert await scalar(session, "SELECT name FROM companies WHERE id = :c", c=s.company_id) == "Nytt Namn AB"

  async def test_only_the_reminder_toggle_moves_its_stamp(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "company_settings", "company_settings_stamp_reminders_enabled_at")
    stamp = "SELECT reminders_enabled_at FROM company_settings WHERE company_id = :c"
    await run(
      session,
      "INSERT INTO company_settings (company_id, user_id, entity_type, send_invoice_reminders, reminders_enabled_at) VALUES (:c, :u, 'aktiebolag', false, '2020-01-01')",
      c=s.company_id,
      u=s.user_id,
    )
    assert await scalar(session, stamp, c=s.company_id) is None
    await run(session, "UPDATE company_settings SET send_invoice_reminders = true WHERE company_id = :c", c=s.company_id)
    enabled = await scalar(session, stamp, c=s.company_id)
    assert enabled is not None
    await run(session, "UPDATE company_settings SET reminders_enabled_at = '2020-01-01' WHERE company_id = :c", c=s.company_id)
    assert await scalar(session, stamp, c=s.company_id) == enabled
    await run(session, "UPDATE company_settings SET send_invoice_reminders = false WHERE company_id = :c", c=s.company_id)
    assert await scalar(session, stamp, c=s.company_id) is None


class TestLedgerDays:
  async def test_a_new_company_is_registered_for_the_ledger_days(self, session: AsyncSession) -> None:
    await attach(session, "companies", "ledger_days_company_insert")
    s = await seed_company(session)
    assert await scalar(session, "SELECT count(*) FROM ledger_account_days_companies WHERE company_id = :c", c=s.company_id) == 1

  async def test_a_posted_verifikat_lands_in_the_account_days_and_its_draft_does_not(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "journal_entry_lines", "ledger_days_lines_insert", "ledger_days_lines_update", "ledger_days_lines_delete")
    await attach(session, "journal_entries", "ledger_days_entries_update", "zz_ledger_days_entry_delete")
    await insert_posted_journal_entry(session, s, voucher_number=1, lines=SALE)
    await insert_draft_journal_entry(session, s)
    days = "SELECT account_number, sum(debit), sum(credit), sum(line_count) FROM ledger_account_days WHERE company_id = :c GROUP BY 1 ORDER BY 1"
    assert await rows(session, days, c=s.company_id) == [("1510", 1000, 0, 1), ("3001", 0, 1000, 1)]

  async def test_line_tags_and_the_tagset_drift_of_a_company_without_tagged_lines(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    assert await scalar(session, "SELECT count(*) FROM public.ledger_tagset_days_drift(:c)", c=s.company_id) == 0


class TestAppendOnly:
  async def test_the_suggestion_log_is_append_only(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "suggestion_log", "suggestion_log_append_only")
    transaction = await insert_transaction(session, s.company_id, s.user_id)
    entry = await scalar(
      session,
      "INSERT INTO suggestion_log (company_id, kind, transaction_id, outcome, actor_type) VALUES (:c, 'bank_line', :t, 'dismissed', 'user') RETURNING id",
      c=s.company_id,
      t=transaction,
    )
    async with refused(session, "suggestion_log is append-only: UPDATE is not allowed"):
      await run(session, "UPDATE suggestion_log SET agent_reason = 'x' WHERE id = :e", e=entry)
    async with refused(session, "suggestion_log is append-only: DELETE is not allowed"):
      await run(session, "DELETE FROM suggestion_log WHERE id = :e", e=entry)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "DELETE FROM suggestion_log WHERE id = :e", e=entry)

  async def test_a_partner_secret_is_revoked_never_deleted(self, session: AsyncSession) -> None:
    await attach(session, "oauth_partner_client_secrets", "oauth_partner_client_secrets_guard")
    secret = await scalar(session, "INSERT INTO oauth_partner_client_secrets (slug, secret_hash) VALUES ('partner', :h) RETURNING id", h="a" * 64)
    async with refused(session, "slug, hash and creation time are fixed") as r:
      await run(session, "UPDATE oauth_partner_client_secrets SET secret_hash = :h WHERE id = :s", h="b" * 64, s=secret)
    assert r.sqlstate == "42501"
    await run(session, "UPDATE oauth_partner_client_secrets SET revoked_at = now() WHERE id = :s", s=secret)
    async with refused(session, "a revoked secret stays revoked"):
      await run(session, "UPDATE oauth_partner_client_secrets SET revoked_at = NULL WHERE id = :s", s=secret)
    async with refused(session, "a secret is revoked, never deleted"):
      await run(session, "DELETE FROM oauth_partner_client_secrets WHERE id = :s", s=secret)

  async def test_an_owner_loan_keeps_who_registered_it_and_is_never_deleted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "owner_loans", "owner_loans_guard")
    party = await scalar(session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Ägare') RETURNING id", c=s.company_id, u=s.user_id)
    loan = await scalar(
      session,
      "INSERT INTO owner_loans (company_id, party_id, direction, account, principal, outstanding, start_date, created_by) VALUES (:c, :p, 'lends', '1360', 1000, 1000, '2026-01-01', :u) RETURNING id",
      c=s.company_id,
      p=party,
      u=s.user_id,
    )
    await run(session, "UPDATE owner_loans SET outstanding = 500 WHERE id = :l", l=loan)
    async with refused(session, "OWNER_LOAN_APPEND_ONLY: who registered a loan and when never change"):
      await run(session, "UPDATE owner_loans SET created_by = NULL WHERE id = :l", l=loan)
    async with refused(session, "OWNER_LOAN_APPEND_ONLY: a loan is repaid or cancelled, never deleted"):
      await run(session, "DELETE FROM owner_loans WHERE id = :l", l=loan)

  async def test_a_holders_earlier_particulars_are_kept(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "party_person_private_history", "party_person_private_history_append_only")
    party = await scalar(session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Ägare') RETURNING id", c=s.company_id, u=s.user_id)
    old = await scalar(
      session, "INSERT INTO party_person_private_history (company_id, party_id, city) VALUES (:c, :p, 'Lund') RETURNING id", c=s.company_id, p=party
    )
    async with refused(session, r"SHARE_REGISTER_APPEND_ONLY: earlier particulars of a holder are kept as they were \(UPDATE refused\)"):
      await run(session, "UPDATE party_person_private_history SET city = 'Malmö' WHERE id = :h", h=old)
    async with refused(session, r"\(DELETE refused\)"):
      await run(session, "DELETE FROM party_person_private_history WHERE id = :h", h=old)
    await run(session, "DELETE FROM parties WHERE id = :p", p=party)
    assert await scalar(session, "SELECT count(*) FROM party_person_private_history WHERE id = :h", h=old) == 0

  async def test_a_booked_contribution_keeps_its_figures_and_is_never_deleted(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "shareholder_contributions", "shareholder_contributions_guard")
    party = await scalar(session, "INSERT INTO parties (company_id, user_id, display_name) VALUES (:c, :u, 'Ägare') RETURNING id", c=s.company_id, u=s.user_id)
    contribution = await scalar(
      session,
      "INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional) VALUES (:c, :p, 'contribution', '2026-03-01', 1000, true) RETURNING id",
      c=s.company_id,
      p=party,
    )
    await run(session, "UPDATE shareholder_contributions SET note = 'Enligt avtal' WHERE id = :x", x=contribution)
    async with refused(session, "CONTRIBUTION_FROZEN: a booked shareholder contribution keeps its figures"):
      await run(session, "UPDATE shareholder_contributions SET amount = 2000 WHERE id = :x", x=contribution)
    async with refused(session, "CONTRIBUTION_APPEND_ONLY"):
      await run(session, "DELETE FROM shareholder_contributions WHERE id = :x", x=contribution)
    registered = await scalar(
      session,
      "INSERT INTO shareholder_contributions (company_id, party_id, kind, promised_on, amount, conditional, status) VALUES (:c, :p, 'contribution', '2026-03-01', 1000, true, 'registered') RETURNING id",
      c=s.company_id,
      p=party,
    )
    await run(session, "UPDATE shareholder_contributions SET status = 'cancelled' WHERE id = :x", x=registered)
    async with refused(session, "CONTRIBUTION_FROZEN: a cancelled shareholder contribution stays cancelled"):
      await run(session, "UPDATE shareholder_contributions SET status = 'registered' WHERE id = :x", x=registered)


async def insert_service_account(session: AsyncSession, s: Seeded, sponsor: UUID | None = None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, 'Integration', :sp, :u) RETURNING id",
    c=s.company_id,
    sp=sponsor or s.user_id,
    u=s.user_id,
  )


async def insert_key(session: AsyncSession, s: Seeded, service_account: UUID, key_hash: str) -> UUID:
  return await scalar(
    session,
    "INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, service_account_id) VALUES (:u, :c, :h, 'gnubok_sk_', :sa) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    h=key_hash,
    sa=service_account,
  )


class TestServiceAccounts:
  async def test_the_sponsor_is_an_owner_or_admin_and_the_only_change_is_the_revocation(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "service_accounts", "service_accounts_guard")
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")
    async with refused(session, "SERVICE_ACCOUNT_SPONSOR_INVALID") as r:
      await insert_service_account(session, s, member)
    assert r.sqlstate == "23514"
    account = await insert_service_account(session, s)
    async with refused(session, "the only change a service account takes is its revocation"):
      await run(session, "UPDATE service_accounts SET name = 'Annan' WHERE id = :a", a=account)
    await run(session, "UPDATE service_accounts SET revoked_at = now(), revoked_by = :u WHERE id = :a", a=account, u=s.user_id)
    async with refused(session, "a revoked service account is final"):
      await run(session, "UPDATE service_accounts SET revoked_by = NULL WHERE id = :a", a=account)

  async def test_the_revocation_reaches_the_keys_and_the_agent_identity(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "service_accounts", "service_accounts_agent_identity", "service_accounts_revoke_keys")
    account = await insert_service_account(session, s)
    key = await insert_key(session, s, account, "f" * 64)
    assert await rows(session, "SELECT kind, display_name, revoked_at FROM agent_identities WHERE service_account_id = :a", a=account) == [
      ("service_account", "Integration", None)
    ]
    await run(session, "UPDATE service_accounts SET revoked_at = now() WHERE id = :a", a=account)
    assert await scalar(session, "SELECT revoked_at IS NOT NULL FROM api_keys WHERE id = :k", k=key) is True
    assert await scalar(session, "SELECT revoked_at IS NOT NULL FROM agent_identities WHERE service_account_id = :a", a=account) is True

  async def test_a_key_of_a_suspended_service_account_is_told_apart(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    account = await insert_service_account(session, s)
    await insert_key(session, s, account, "e" * 64)
    assert await scalar(session, "SELECT public.service_account_is_active(:a)", a=account) is True
    assert await scalar(session, "SELECT public.service_account_key_refusal(:h)", h="e" * 64) is None
    await run(session, "UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u", c=s.company_id, u=s.user_id)
    assert await scalar(session, "SELECT public.service_account_is_active(:a)", a=account) is False
    assert await scalar(session, "SELECT public.service_account_key_refusal(:h)", h="e" * 64) == "SERVICE_ACCOUNT_SUSPENDED"
    assert await scalar(session, "SELECT public.service_account_key_refusal(:h)", h="d" * 64) is None


class TestAgentIdentities:
  async def test_only_the_sponsor_pauses_and_resumes_an_agent(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    identity = await scalar(
      session, "INSERT INTO agent_identities (sponsor_user_id, kind, display_name) VALUES (:u, 'api_key', 'Nyckel') RETURNING id", u=s.user_id
    )
    stranger = await insert_user(session)
    async with as_user(session, stranger):
      async with refused(session, "AGENT_IDENTITY_NOT_FOUND") as r:
        await run(session, "SELECT public.pause_agent_identity(:i)", i=identity)
    assert r.sqlstate == "P0002"
    async with as_user(session, s.user_id):
      await run(session, "SELECT public.pause_agent_identity(:i)", i=identity)
      assert await rows(session, "SELECT paused_at IS NOT NULL, paused_by FROM agent_identities WHERE id = :i", i=identity) == [(True, s.user_id)]
      await run(session, "SELECT public.resume_agent_identity(:i)", i=identity)
      assert await rows(session, "SELECT paused_at, paused_by FROM agent_identities WHERE id = :i", i=identity) == [(None, None)]
    async with refused(session, "AGENT_IDENTITY_NOT_FOUND"):
      await run(session, "SELECT public.pause_agent_identity(:i)", i=identity)


class TestPayments:
  async def test_payment_history_is_never_truncated(self, session: AsyncSession) -> None:
    await attach(session, "payment_order_events", "refuse_payment_order_events_truncate")
    async with refused(session, "payment_order_events cannot be truncated: payment history is kept") as r:
      await run(session, "TRUNCATE payment_order_events")
    assert r.sqlstate == "23514"


PAID_OUT = (Line("5410", debit_amount=100), Line("1930", credit_amount=100))


async def bank_row_and_its_voucher(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID]:
  cash = await insert_cash_account(session, s.company_id, "1930")
  transaction = await insert_transaction(session, s.company_id, s.user_id, cash_account_id=cash)
  return transaction, await insert_posted_bank_journal_entry(session, s, transaction_id=transaction, voucher_number=1, lines=PAID_OUT)


async def supplier_invoice_order(session: AsyncSession, s: Seeded, *, status: str = "executed", e2e: str = "e1") -> tuple[UUID, UUID]:
  supplier = await scalar(
    session,
    "INSERT INTO suppliers (user_id, company_id, name, supplier_type, country) VALUES (:u, :c, 'Lev AB', 'swedish_business', 'SE') RETURNING id",
    u=s.user_id,
    c=s.company_id,
  )
  invoice = await scalar(
    session,
    "INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, "
    + "subtotal, vat_amount, total, paid_amount, remaining_amount) "
    + "VALUES (:u, :c, :s, 1, 'LF-1', '2026-06-01', '2026-07-01', 'approved', 'SEK', 1000, 0, 1000, 0, 1000) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    s=supplier,
  )
  cash = await insert_cash_account(session, s.company_id, "1930")
  order = await scalar(
    session,
    "INSERT INTO payment_orders (company_id, user_id, purpose, amount, requested_execution_date, cash_account_id, debtor_snapshot, payee_type, payee_name, "
    + "payee_bankgiro, payee_source, reference_type, reference, idempotency_key, supplier_invoice_id, status, provider, end_to_end_id) "
    + "VALUES (:c, :u, 'supplier_invoice', 1000, '2026-06-30', :ca, '{}'::jsonb, 'bankgiro', 'Lev AB', '1234567', 'invoice', 'message', 'LF-1', 'k1', :i, :st, 'open_payments', :e) RETURNING id",
    c=s.company_id,
    u=s.user_id,
    ca=cash,
    i=invoice,
    st=status,
    e=e2e,
  )
  return invoice, order


async def supplier_payment(session: AsyncSession, s: Seeded, invoice: UUID, amount: str, transaction: UUID | None = None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, transaction_id) VALUES (:u, :c, :i, '2026-06-30', CAST(:a AS numeric), 'SEK', :t) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    i=invoice,
    a=amount,
    t=transaction,
  )


class TestPaymentOrderSettlement:
  async def test_an_executed_order_is_settled_by_a_payment_within_an_ore(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "supplier_invoice_payments", "settle_payment_order_on_supplier_payment", "unsettle_payment_order_on_supplier_payment_delete")
    invoice, order = await supplier_invoice_order(session, s)
    settled = "SELECT supplier_invoice_payment_id FROM payment_orders WHERE id = :o"
    await supplier_payment(session, s, invoice, "999.98")
    assert await scalar(session, settled, o=order) is None
    payment = await supplier_payment(session, s, invoice, "999.99")
    assert await scalar(session, settled, o=order) == payment
    assert await rows(session, "SELECT event_type, detail->>'by' FROM payment_order_events WHERE payment_order_id = :o", o=order) == [("matched", "amount")]
    await run(session, "DELETE FROM supplier_invoice_payments WHERE id = :p", p=payment)
    assert await rows(session, "SELECT supplier_invoice_payment_id, matched_at FROM payment_orders WHERE id = :o", o=order) == [(None, None)]
    assert await scalar(session, "SELECT count(*) FROM payment_order_events WHERE payment_order_id = :o AND event_type = 'unmatched'", o=order) == 1

  async def test_a_bank_row_naming_another_of_our_orders_does_not_settle_by_amount(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "supplier_invoice_payments", "settle_payment_order_on_supplier_payment")
    invoice, order = await supplier_invoice_order(session, s)
    transaction = await insert_transaction(session, s.company_id, s.user_id, amount=-1000)
    await run(session, "UPDATE transactions SET end_to_end_id = :e WHERE id = :t", e="ACC" + "0" * 32, t=transaction)
    await supplier_payment(session, s, invoice, "1000", transaction)
    assert await scalar(session, "SELECT supplier_invoice_payment_id FROM payment_orders WHERE id = :o", o=order) is None


class TestTransactions:
  async def test_the_rows_own_booking_clears_the_reconciliation_method(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "transactions", "transactions_own_booking_clears_method")
    transaction, own = await bank_row_and_its_voucher(session, s)
    method = "SELECT reconciliation_method FROM transactions WHERE id = :t"
    await run(session, "UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :t", t=transaction)
    await run(session, "UPDATE transactions SET journal_entry_id = :e WHERE id = :t", e=own, t=transaction)
    assert await scalar(session, method, t=transaction) is None
    await run(session, "UPDATE transactions SET reconciliation_method = 'manual' WHERE id = :t", t=transaction)
    await run(session, "UPDATE transactions SET journal_entry_id = NULL WHERE id = :t", t=transaction)
    assert await scalar(session, method, t=transaction) == "manual"

  async def test_the_link_basis_follows_the_link_unless_the_same_update_stamped_it(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "transactions", "transactions_link_basis_1_note_stamp", "transactions_link_basis_2_follows_link")
    transaction, own = await bank_row_and_its_voucher(session, s)
    basis = "SELECT link_basis FROM transactions WHERE id = :t"
    await run(session, "UPDATE transactions SET journal_entry_id = :e, link_basis = 'user_confirmed' WHERE id = :t", e=own, t=transaction)
    assert await scalar(session, basis, t=transaction) == "user_confirmed"
    await run(session, "UPDATE transactions SET journal_entry_id = NULL WHERE id = :t", t=transaction)
    assert await scalar(session, basis, t=transaction) is None


async def insert_sie_import(session: AsyncSession, s: Seeded, *, status: str = "completed") -> UUID:
  return await scalar(
    session,
    "INSERT INTO sie_imports (company_id, user_id, filename, file_hash, sie_type, status, fiscal_year_start, fiscal_year_end) VALUES (:c, :u, 'bok.se', md5(gen_random_uuid()::text), 4, :st, '2026-01-01', '2026-12-31') RETURNING id",
    c=s.company_id,
    u=s.user_id,
    st=status,
  )


class TestSieImports:
  async def test_the_undone_stamp_is_set_when_the_job_is_undone(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "sie_imports", "stamp_sie_undone_at")
    batch = await insert_sie_import(session, s)
    await run(session, "UPDATE sie_imports SET job_state = 'undone', job_phase = 'undo' WHERE id = :b", b=batch)
    assert await scalar(session, "SELECT undone_at IS NOT NULL FROM sie_imports WHERE id = :b", b=batch) is True

  @pytest.mark.xfail(strict=True, reason="role-gated on Supabase's client roles: Fortknox's single role writes the stamp (DECISIONS 2026-11-30)")
  async def test_a_client_cannot_write_the_undone_stamp(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "sie_imports", "stamp_sie_undone_at")
    batch = await insert_sie_import(session, s)
    await run(session, "UPDATE sie_imports SET undone_at = now() WHERE id = :b", b=batch)
    assert await scalar(session, "SELECT undone_at FROM sie_imports WHERE id = :b", b=batch) is None

  async def test_a_voucher_of_an_undone_import_is_not_restored(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "journal_entries", "retain_sie_undo_reversal")
    stornos = iter(range(10, 20))

    async def reversed_import(number: int) -> tuple[UUID, UUID]:
      entry = await insert_posted_journal_entry(session, s, voucher_number=number, source_type="import", lines=SALE)
      storno = await insert_posted_journal_entry(
        session,
        s,
        voucher_number=next(stornos),
        source_type="storno",
        reverses_id=entry,
        lines=(Line("1510", credit_amount=1000), Line("3001", debit_amount=1000)),
      )
      await run(session, "UPDATE journal_entries SET status = 'reversed', reversed_by_id = :st WHERE id = :e", st=storno, e=entry)
      return entry, await scalar(session, "SELECT import_batch_id FROM journal_entries WHERE id = :e", e=entry)

    undone, batch = await reversed_import(1)
    restored, _kept_batch = await reversed_import(2)
    await run(session, "UPDATE sie_imports SET status = 'undone' WHERE id = :b", b=batch)
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    async with refused(session, "Voucher of an undone SIE import cannot be restored; its storno must stay"):
      await run(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :e", e=undone)
    await run(session, "UPDATE journal_entries SET status = 'posted' WHERE id = :e", e=restored)


class TestSuggestions:
  async def test_an_operations_outcome_decides_its_suggestion(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "pending_operations", "pending_operations_sync_suggestion")

    async def suggestion(status: str, reason: str | None = None) -> tuple:
      op = await scalar(
        session,
        "INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, preview_data) VALUES (:u, :c, 'enable_package', 'Förslag', '{}', '{}') RETURNING id",
        u=s.user_id,
        c=s.company_id,
      )
      await run(
        session,
        "INSERT INTO company_suggestions (company_id, suggestion_key, detector, state, pending_operation_id) VALUES (:c, :k, 'hide-unused', 'open', :o)",
        c=s.company_id,
        k=f"hide_module:{uuid4().hex[:8]}",
        o=op,
      )
      await run(session, "UPDATE pending_operations SET status = :st, rejection_reason = :r, resolved_at = now() WHERE id = :o", st=status, r=reason, o=op)
      return (
        (await session.execute(text("SELECT state, snoozed_until IS NOT NULL FROM company_suggestions WHERE pending_operation_id = :o"), {"o": op}))
        .one()
        ._tuple()
      )

    assert await suggestion("rejected", " Visa aldrig ") == ("declined", False)
    assert await suggestion("rejected", "Inte nu") == ("snoozed", True)


class TestFiscalPeriodFrameworks:
  async def test_a_new_year_takes_the_previous_years_framework_or_the_companys(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "fiscal_periods", "seed_fiscal_period_framework")
    first = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    framework = "SELECT framework, source FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"
    assert (await session.execute(text(framework), {"p": first})).one()._tuple() == ("k2", "company_default")
    await run(session, "UPDATE fiscal_period_frameworks SET framework = 'k3', source = 'annual_report' WHERE fiscal_period_id = :p", p=first)
    second = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2028, 1, 1), period_end=date(2028, 12, 31), name="2028")
    assert (await session.execute(text(framework), {"p": second})).one()._tuple() == ("k3", "previous_year")

  async def test_a_change_of_legal_form_resets_the_open_years_framework(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "companies", "sync_fiscal_period_frameworks_on_form_change")
    closed = await insert_fiscal_period(
      session, s.user_id, s.company_id, is_closed=True, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    )
    # seed_fiscal_period_framework gave each year its row.
    for period in (s.fiscal_period_id, closed):
      await run(
        session,
        "UPDATE fiscal_period_frameworks SET framework = 'k3', source = 'annual_report' WHERE company_id = :c AND fiscal_period_id = :p",
        c=s.company_id,
        p=period,
      )
    async with as_user(session, s.user_id):
      await run(session, "UPDATE companies SET entity_type = 'enskild_firma' WHERE id = :c", c=s.company_id)
    framework = "SELECT framework, source, previous_framework, user_id FROM fiscal_period_frameworks WHERE fiscal_period_id = :p"
    assert (await session.execute(text(framework), {"p": s.fiscal_period_id})).one()._tuple() == ("k2", "company_default", "k3", s.user_id)
    assert (await session.execute(text(framework), {"p": closed})).one()._tuple() == ("k3", "annual_report", None, None)


class TestJournalEntries:
  async def test_the_commit_records_who_committed(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "journal_entries", "stamp_journal_entry_verified_principal")
    async with as_user(session, s.user_id):
      entry = await insert_posted_journal_entry(session, s, voucher_number=1, lines=SALE)
    row = (await session.execute(text("SELECT committed_auth_role, committed_auth_uid FROM journal_entries WHERE id = :e"), {"e": entry})).one()
    assert row.committed_auth_role is not None and row.committed_auth_uid == s.user_id
    draft = await insert_draft_journal_entry(session, s)
    assert await rows(session, "SELECT committed_auth_role, committed_auth_uid FROM journal_entries WHERE id = :e", e=draft) == [(None, None)]


class TestCollections:
  async def test_a_connection_change_is_recorded(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "collection_connections", "collection_connections_record_event")
    connection = await insert_connection(session, s)
    await run(session, "UPDATE collection_connections SET updated_at = now() WHERE id = :c", c=connection)
    assert await rows(session, "SELECT from_state, to_state FROM collection_connection_events WHERE connection_id = :c", c=connection) == [(None, "active")]


class TestSigning:
  async def test_the_sandbox_teardown_needs_the_flag_and_a_sandbox_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    teardown = "SELECT public.signing_in_sandbox_teardown(:c)"
    await run(
      session, "INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)", c=s.company_id, u=s.user_id
    )
    assert not await scalar(session, teardown, c=s.company_id)
    await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")
    assert await scalar(session, teardown, c=s.company_id) is True
    assert await scalar(session, teardown, c=uuid4()) is False

  async def test_a_signing_request_keeps_what_it_is_and_a_closed_one_only_takes_its_sealed_copies(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "signing_requests", "signing_requests_guard")
    document = await insert_document(session, s, None)
    request = await scalar(
      session,
      "INSERT INTO signing_requests (company_id, created_by, created_via, document_id, document_sha256, title, expires_at) VALUES (:c, :u, 'app', :d, :h, 'Årsredovisning', now() + interval '30 days') RETURNING id",
      c=s.company_id,
      u=s.user_id,
      d=document,
      h="c" * 64,
    )
    async with refused(session, "SIGNING_REQUEST_FROZEN") as r:
      await run(session, "UPDATE signing_requests SET title = 'Annat' WHERE id = :r", r=request)
    assert r.sqlstate == "23001"
    await run(session, "UPDATE signing_requests SET status = 'cancelled', cancelled_at = now() WHERE id = :r", r=request)
    async with refused(session, "SIGNING_REQUEST_CLOSED"):
      await run(session, "UPDATE signing_requests SET status = 'open', cancelled_at = NULL WHERE id = :r", r=request)
    assert (await session.execute(text("DELETE FROM signing_requests WHERE id = :r"), {"r": request})).rowcount == 1


class TestLedgerDaysDelete:
  async def test_a_deleted_posted_verifikat_leaves_the_account_days_and_a_deleted_draft_never_was_in_them(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "journal_entry_lines", "ledger_days_lines_insert", "ledger_days_lines_update", "ledger_days_lines_delete")
    await attach(session, "journal_entries", "ledger_days_entries_update", "zz_ledger_days_entry_delete")
    posted = await insert_posted_journal_entry(session, s, voucher_number=1, lines=SALE)
    await insert_posted_journal_entry(session, s, voucher_number=2, lines=(Line("1510", debit_amount=250), Line("3001", credit_amount=250)))
    draft = await insert_draft_journal_entry(session, s)
    days = "SELECT account_number, sum(debit), sum(credit), sum(line_count) FROM ledger_account_days WHERE company_id = :c GROUP BY 1 ORDER BY 1"
    assert await rows(session, days, c=s.company_id) == [("1510", 1250, 0, 2), ("3001", 0, 1250, 2)]
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "DELETE FROM journal_entries WHERE id = :e", e=draft)
    assert await rows(session, days, c=s.company_id) == [("1510", 1250, 0, 2), ("3001", 0, 1250, 2)]
    await run(session, "DELETE FROM journal_entries WHERE id = :e", e=posted)
    assert await rows(session, days, c=s.company_id) == [("1510", 250, 0, 1), ("3001", 0, 250, 1)]


async def stockholm_today(session: AsyncSession) -> date:
  return await scalar(session, "SELECT public.stockholm_today()")


async def holder(session: AsyncSession, s: Seeded, name: str, *, kind: str = "person", origin: str = "bolaget") -> UUID:
  return await scalar(
    session,
    "INSERT INTO parties (company_id, user_id, display_name, kind, origin) VALUES (:c, :u, :n, :k, :o) RETURNING id",
    c=s.company_id,
    u=s.user_id,
    n=name,
    k=kind,
    o=origin,
  )


async def share_class(session: AsyncSession, s: Seeded, code: str = "A", votes: int = 1) -> UUID:
  return await scalar(
    session, "INSERT INTO share_classes (company_id, code, votes_per_share) VALUES (:c, :code, :v) RETURNING id", c=s.company_id, code=code, v=votes
  )


EVENT_COLUMNS = (
  "share_class_id",
  "to_share_class_id",
  "from_party_id",
  "to_party_id",
  "range_start",
  "range_end",
  "transfer_reason",
  "ratio",
  "corrects_event_id",
  "note",
  "based_on_event_number",
  "occurred_on",
)


async def entry(session: AsyncSession, s: Seeded, kind: str, day: date | str, **values: object) -> tuple[UUID, int]:
  """One aktiebok entry as Accounted's pg tests insert it, the fixture user named as the writer."""
  assert set(values) <= set(EVENT_COLUMNS), set(values) - set(EVENT_COLUMNS)
  columns = "".join(f", {c}" for c in values)
  params = "".join(f", :{c}" for c in values)
  if isinstance(values.get("occurred_on"), str):
    values["occurred_on"] = date.fromisoformat(values["occurred_on"])
  result = await session.execute(
    text(
      f"INSERT INTO share_register_events (company_id, event_date, kind, created_by{columns}) "
      + f"VALUES (:company, :day, :kind, :user{params}) RETURNING id, event_number"
    ),
    {"company": s.company_id, "day": date.fromisoformat(day) if isinstance(day, str) else day, "kind": kind, "user": s.user_id, **values},
  )
  return tuple(result.one())


async def aktiebok(session: AsyncSession) -> None:
  """The aktiebok's head triggers. Each of Accounted's statements committed on its own, so the deferred replay check
  runs per statement here."""
  await attach(session, "share_register_events", "share_register_events_append_only", "share_register_events_number", "share_register_events_validate")
  await run(session, "SET CONSTRAINTS share_register_events_validate IMMEDIATE")


async def state(session: AsyncSession, s: Seeded, as_of: str | None = None) -> list[tuple]:
  return await rows(
    session, "SELECT party_id, range_start, range_end FROM public.share_register_state(:c, :d)", c=s.company_id, d=as_of and date.fromisoformat(as_of)
  )


async def notes(session: AsyncSession, s: Seeded) -> list[tuple]:
  return await rows(
    session,
    "SELECT note, event_date, created_by FROM share_register_events WHERE company_id = :c AND kind = 'anteckning' ORDER BY event_number",
    c=s.company_id,
  )


class TestShareRegisterEntries:
  async def test_entries_are_numbered_per_company_and_never_updated_or_deleted(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna = await share_class(session, s), await holder(session, s, "Anna")
    first = await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=500)
    second = await entry(session, s, "nyemission", "2021-01-10", share_class_id=cls, to_party_id=anna, range_start=501, range_end=600)
    assert [first[1], second[1]] == [1, 2]
    other = await seed_company(session)
    other_cls, bo = await share_class(session, other), await holder(session, other, "Bo")
    assert (await entry(session, other, "bildande", "2020-01-10", share_class_id=other_cls, to_party_id=bo, range_start=1, range_end=10))[1] == 1
    async with refused(session, re.escape("SHARE_REGISTER_APPEND_ONLY: the aktiebok is append-only (UPDATE refused); correct with a rattelse entry")) as r:
      await run(session, "UPDATE share_register_events SET note = 'x' WHERE id = :e", e=first[0])
    assert r.sqlstate == "23514"
    async with refused(session, re.escape("(DELETE refused)")):
      await run(session, "DELETE FROM share_register_events WHERE id = :e", e=second[0])
    await run(session, "SELECT set_config('gnubok.allow_delete', 'true', true)")
    await run(session, "DELETE FROM share_register_events WHERE id = :e", e=second[0])
    assert await scalar(session, "SELECT count(*) FROM share_register_events WHERE company_id = :c", c=s.company_id) == 1

  async def test_an_entry_is_checked_against_the_newest_entry_and_never_dated_after_today(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    first = await entry(session, s, "anteckning", "2021-01-01", note="first", based_on_event_number=0)
    assert first[1] == 1
    assert (await entry(session, s, "anteckning", "2021-01-01", note="second", based_on_event_number=1))[1] == 2
    async with refused(session, re.escape("SHARE_REGISTER_STALE: the aktiebok has entry 2 and this entry was checked against entry 1")):
      await entry(session, s, "anteckning", "2021-01-01", note="late", based_on_event_number=1)
    async with refused(session, "SHARE_REGISTER_STALE"):
      await entry(session, s, "anteckning", "2021-01-01", note="ahead", based_on_event_number=7)
    assert (await entry(session, s, "anteckning", "2021-01-01", note="unchecked"))[1] == 3
    today = await stockholm_today(session)
    async with refused(session, "BOLAGET_DATES_INVALID: an aktiebok entry cannot be dated in the future"):
      await entry(session, s, "anteckning", today + timedelta(days=1), note="x")
    await entry(session, s, "anteckning", today, note="x")
    fix = await entry(session, s, "rattelse", "2021-01-03", note="fel", corrects_event_id=first[0])
    async with refused(session, "SHARE_REGISTER_CORRECTION_INVALID: a rattelse voids one earlier entry that is not itself a rattelse"):
      await entry(session, s, "rattelse", "2021-01-04", note="x", corrects_event_id=fix[0])

  async def test_a_signed_in_caller_is_the_writer_and_a_day_of_the_event_not_earlier_is_not_kept(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    admin = await insert_user(session)
    await insert_company_member(session, s.company_id, admin, "admin")
    async with as_user(session, admin):
      written = await entry(session, s, "anteckning", "2021-01-01", note="x", occurred_on="2021-01-01")
    assert await rows(session, "SELECT created_by, occurred_on FROM share_register_events WHERE id = :e", e=written[0]) == [(admin, None)]
    service = await entry(session, s, "anteckning", "2021-01-02", note="y")
    assert await scalar(session, "SELECT created_by FROM share_register_events WHERE id = :e", e=service[0]) == s.user_id

  async def test_an_avstamningsbolag_takes_no_entries(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna = await share_class(session, s), await holder(session, s, "Anna")
    await run(session, "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)", c=s.company_id)
    async with refused(session, "SHARE_REGISTER_AVSTAMNINGSBOLAG: the central securities depository keeps the aktiebok"):
      await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=10)


class TestShareRegisterReplay:
  async def test_an_issue_on_share_numbers_already_held_is_refused(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna, bo = await share_class(session, s), await holder(session, s, "Anna"), await holder(session, s, "Bo")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=500)
    async with refused(session, re.escape("SHARE_REGISTER_RANGE_TAKEN: shares 400 to 500 are already held (entry 2)")) as r:
      await entry(session, s, "nyemission", "2021-01-10", share_class_id=cls, to_party_id=bo, range_start=400, range_end=700)
    assert r.sqlstate == "23514"
    assert await scalar(session, "SELECT count(*) FROM share_register_events WHERE company_id = :c", c=s.company_id) == 1

  async def test_only_shares_the_transferor_holds_on_the_day_move_and_the_state_answers_as_of_a_date(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna, bo = await share_class(session, s), await holder(session, s, "Anna"), await holder(session, s, "Bo")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=100)
    for day, transferor, transferee, start, end in (("2021-01-01", bo, anna, 1, 10), ("2019-01-01", anna, bo, 1, 10), ("2021-01-01", anna, bo, 90, 110)):
      async with refused(session, "SHARE_REGISTER_NOT_HELD"):
        await entry(
          session,
          s,
          "overlatelse",
          day,
          share_class_id=cls,
          from_party_id=transferor,
          to_party_id=transferee,
          range_start=start,
          range_end=end,
          transfer_reason="kop",
        )
    await entry(
      session, s, "overlatelse", "2021-01-01", share_class_id=cls, from_party_id=anna, to_party_id=bo, range_start=41, range_end=60, transfer_reason="gava"
    )
    assert await state(session, s, "2020-12-31") == [(anna, 1, 100)]
    assert await state(session, s) == [(anna, 1, 40), (bo, 41, 60), (anna, 61, 100)]
    async with refused(session, "SHARE_REGISTER_NOT_HELD"):
      await entry(session, s, "indragning", "2022-01-01", share_class_id=cls, from_party_id=anna, range_start=41, range_end=50)

  async def test_a_split_renumbers_and_a_misaligned_sammanlaggning_is_refused(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna, bo = await share_class(session, s), await holder(session, s, "Anna"), await holder(session, s, "Bo")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=3)
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=bo, range_start=4, range_end=10)
    await entry(session, s, "split", "2021-01-01", ratio=10)
    assert await state(session, s) == [(anna, 1, 30), (bo, 31, 100)]
    async with refused(session, re.escape("SHARE_REGISTER_RATIO_MISALIGNED: shares 1 to 30 cannot be combined 20 to 1 (entry 4)")):
      await entry(session, s, "sammanlaggning", "2022-01-01", ratio=20)

  async def test_a_rattelse_voids_an_entry_unless_later_entries_moved_its_shares(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls = await share_class(session, s)
    anna, bo, cia = await holder(session, s, "Anna"), await holder(session, s, "Bo"), await holder(session, s, "Cia")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=100)
    wrong = await entry(
      session, s, "overlatelse", "2021-01-01", share_class_id=cls, from_party_id=anna, to_party_id=bo, range_start=1, range_end=50, transfer_reason="kop"
    )
    await entry(session, s, "rattelse", "2021-02-01", corrects_event_id=wrong[0], note="Fel köpare")
    await entry(
      session, s, "overlatelse", "2021-01-01", share_class_id=cls, from_party_id=anna, to_party_id=cia, range_start=1, range_end=50, transfer_reason="kop"
    )
    assert await state(session, s) == [(cia, 1, 50), (anna, 51, 100)]

    t = await seed_company(session)
    t_cls, t_anna, t_bo = await share_class(session, t), await holder(session, t, "Anna"), await holder(session, t, "Bo")
    issue = await entry(session, t, "nyemission", "2020-01-10", share_class_id=t_cls, to_party_id=t_anna, range_start=1, range_end=10)
    await entry(
      session, t, "overlatelse", "2021-01-01", share_class_id=t_cls, from_party_id=t_anna, to_party_id=t_bo, range_start=1, range_end=10, transfer_reason="kop"
    )
    async with refused(session, "SHARE_REGISTER_NOT_HELD"):
      await entry(session, t, "rattelse", "2021-02-01", corrects_event_id=issue[0], note="x")

  async def test_the_replay_lists_each_range_and_the_state_joins_a_holders_adjacent_ones(self, session: AsyncSession) -> None:
    await aktiebok(session)
    s = await seed_company(session)
    cls, anna = await share_class(session, s), await holder(session, s, "Anna")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=10)
    await entry(session, s, "nyemission", "2021-01-10", share_class_id=cls, to_party_id=anna, range_start=11, range_end=20)
    replay = "SELECT share_class_id, party_id, range_start, range_end FROM public.share_register_replay(:c, :d)"
    assert await rows(session, replay, c=s.company_id, d=None) == [(cls, anna, 1, 10), (cls, anna, 11, 20)]
    assert await rows(session, replay, c=s.company_id, d=date(2020, 12, 31)) == [(cls, anna, 1, 10)]
    whole = "SELECT share_class_id, party_id, range_start, range_end, share_count FROM public.share_register_state(:c)"
    assert await rows(session, whole, c=s.company_id) == [(cls, anna, 1, 20, 20)]


COMPLETE = (
  "INSERT INTO share_register_settings (company_id, setup_completed_at, setup_completed_by) VALUES (:c, '2001-01-01', :u) "
  + "ON CONFLICT (company_id) DO UPDATE SET setup_completed_at = excluded.setup_completed_at, setup_completed_by = excluded.setup_completed_by"
)
UPPLAGD = (
  "Aktieboken är upplagd: bolagets samtliga aktier är införda. Härefter dateras varje anteckning den dag den förs in. "
  + "En aktiebok som fördes tidigare ska bevaras i minst tio år (5 kap. 3 § ABL)."
)


async def register_with_holder(session: AsyncSession, name: str = "Anna Ek") -> tuple[Seeded, UUID, UUID]:
  """A company whose aktiebok holds shares 1 to 500 for one holder, carried over from an earlier register."""
  await aktiebok(session)
  s = await seed_company(session)
  cls, anna = await share_class(session, s), await holder(session, s, name)
  await entry(session, s, "ingaende", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=500)
  return s, cls, anna


async def setup_triggers(session: AsyncSession) -> None:
  await attach(session, "share_register_settings", "share_register_settings_setup", "share_register_settings_setup_note")


class TestShareRegisterSetup:
  async def test_completing_the_setup_needs_shares_and_is_not_for_an_avstamningsbolag(self, session: AsyncSession) -> None:
    await aktiebok(session)
    await setup_triggers(session)
    s = await seed_company(session)
    async with refused(session, "SHARE_REGISTER_EMPTY: the aktiebok holds no shares") as r:
      await run(session, COMPLETE, c=s.company_id, u=s.user_id)
    assert r.sqlstate == "23514"
    t, _cls, _anna = await register_with_holder(session)
    await run(session, "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)", c=t.company_id)
    async with refused(session, "SHARE_REGISTER_AVSTAMNINGSBOLAG"):
      await run(session, COMPLETE, c=t.company_id, u=t.user_id)

  async def test_the_setup_is_stamped_noted_once_and_never_reopened(self, session: AsyncSession) -> None:
    s, _cls, _anna = await register_with_holder(session)
    await setup_triggers(session)
    await run(session, "INSERT INTO share_register_settings (company_id) VALUES (:c)", c=s.company_id)
    assert await notes(session, s) == []
    await run(session, COMPLETE, c=s.company_id, u=s.user_id)
    settings = "SELECT setup_completed_at = now(), setup_completed_by FROM share_register_settings WHERE company_id = :c"
    assert await rows(session, settings, c=s.company_id) == [(True, s.user_id)]
    assert await notes(session, s) == [(UPPLAGD, await stockholm_today(session), s.user_id)]
    for change in ("setup_completed_at = NULL", "setup_completed_at = now() - interval '1 day'", "setup_completed_by = NULL"):
      async with refused(session, "SHARE_REGISTER_SETUP_COMPLETE: the aktiebok is in use; its setup cannot be reopened or completed again"):
        await run(session, f"UPDATE share_register_settings SET {change} WHERE company_id = :c", c=s.company_id)
    await run(session, "UPDATE share_register_settings SET roles_seeded_at = now() WHERE company_id = :c", c=s.company_id)
    assert len(await notes(session, s)) == 1

  async def test_a_signed_in_caller_completes_it_in_their_name(self, session: AsyncSession) -> None:
    s, _cls, _anna = await register_with_holder(session)
    await setup_triggers(session)
    admin = await insert_user(session)
    await insert_company_member(session, s.company_id, admin, "admin")
    async with as_user(session, admin):
      await run(session, COMPLETE, c=s.company_id, u=s.user_id)
    assert await scalar(session, "SELECT setup_completed_by FROM share_register_settings WHERE company_id = :c", c=s.company_id) == admin
    assert [n[2] for n in await notes(session, s)] == [admin]

  async def test_once_in_use_an_entry_carries_the_day_it_is_made_and_takes_no_opening_holding(self, session: AsyncSession) -> None:
    s, cls, anna = await register_with_holder(session)
    await setup_triggers(session)
    days = "SELECT event_date, occurred_on FROM share_register_events WHERE id = :e"
    before = await entry(session, s, "nyemission", "2021-06-01", share_class_id=cls, to_party_id=anna, range_start=501, range_end=550)
    assert await rows(session, days, e=before[0]) == [(date(2021, 6, 1), None)]
    await run(session, COMPLETE, c=s.company_id, u=s.user_id)
    issued = await entry(session, s, "nyemission", "2022-06-01", share_class_id=cls, to_party_id=anna, range_start=551, range_end=600)
    assert await rows(session, days, e=issued[0]) == [(await stockholm_today(session), date(2022, 6, 1))]
    async with refused(session, "SHARE_REGISTER_SETUP_COMPLETE: the aktiebok is in use; an opening holding is entered only while it is set up"):
      await entry(session, s, "ingaende", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=601, range_end=700)


async def holder_triggers(session: AsyncSession) -> None:
  await attach(session, "parties", "parties_share_register_guard", "parties_share_register_note")


class TestShareRegisterHolders:
  async def test_a_holders_new_name_is_entered_as_a_dated_note(self, session: AsyncSession) -> None:
    s, _cls, anna = await register_with_holder(session)
    await holder_triggers(session)
    await run(session, "UPDATE parties SET display_name = 'Anna Ek Berg' WHERE id = :p", p=anna)
    assert await notes(session, s) == [("Anna Ek Berg: namnet ändrat från Anna Ek till Anna Ek Berg.", await stockholm_today(session), None)]

  async def test_an_organisationsnummer_entered_or_removed_is_noted(self, session: AsyncSession) -> None:
    await aktiebok(session)
    await holder_triggers(session)
    s = await seed_company(session)
    cls, company = await share_class(session, s), await holder(session, s, "Ek Holding AB", kind="company")
    await entry(session, s, "ingaende", "2020-01-10", share_class_id=cls, to_party_id=company, range_start=1, range_end=100)
    await run(session, "UPDATE parties SET org_number = '5560000001' WHERE id = :p", p=company)
    await run(session, "UPDATE parties SET org_number = '5566661012' WHERE id = :p", p=company)
    await run(session, "UPDATE parties SET org_number = NULL WHERE id = :p", p=company)
    assert [n[0] for n in await notes(session, s)] == [
      "Ek Holding AB: organisationsnummer 5560000001 infört.",
      "Ek Holding AB: organisationsnumret ändrat från 5560000001 till 5566661012.",
      "Ek Holding AB: organisationsnummer 5566661012 borttaget.",
    ]

  async def test_a_party_the_register_does_not_name_and_an_avstamningsbolag_get_no_note(self, session: AsyncSession) -> None:
    s, _cls, anna = await register_with_holder(session)
    await holder_triggers(session)
    customer = await holder(session, s, "Kund AB", kind="company", origin="manual")
    await run(session, "UPDATE parties SET display_name = 'Kund Sverige AB' WHERE id = :p", p=customer)
    await run(session, "UPDATE parties SET legal_name = 'Anna Ek' WHERE id = :p", p=anna)
    assert await notes(session, s) == []
    await run(session, "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)", c=s.company_id)
    await run(session, "UPDATE parties SET display_name = 'Anna Berg' WHERE id = :p", p=anna)
    assert await notes(session, s) == []

  async def test_only_the_owner_or_an_admin_renames_a_holder(self, session: AsyncSession) -> None:
    s, _cls, anna = await register_with_holder(session)
    await holder_triggers(session)
    rename = "UPDATE parties SET display_name = 'A. Ek' WHERE id = :p"
    for role in ("member", "viewer"):
      user = await insert_user(session)
      await insert_company_member(session, s.company_id, user, role)
      async with as_user(session, user):
        async with refused(session, "SHARE_REGISTER_HOLDER_ADMIN_ONLY: only the owner or an admin changes the name or the organisationsnummer") as r:
          await run(session, rename, p=anna)
      assert r.sqlstate == "42501"
    assert await notes(session, s) == []
    customer = await holder(session, s, "Kund AB", kind="company", origin="manual")
    async with as_user(session, user):
      await run(session, "UPDATE parties SET display_name = 'Kund Sverige AB' WHERE id = :p", p=customer)
    async with as_user(session, s.user_id):
      await run(session, rename, p=anna)
    assert [(n[0], n[2]) for n in await notes(session, s)] == [("A. Ek: namnet ändrat från Anna Ek till A. Ek.", s.user_id)]

  async def test_the_guard_holds_inside_another_rows_trigger(self, session: AsyncSession) -> None:
    await aktiebok(session)
    await holder_triggers(session)
    s = await seed_company(session)
    cls = await share_class(session, s)
    supplier, party = (
      await session.execute(
        text("INSERT INTO suppliers (company_id, user_id, name) VALUES (:c, :u, 'Ek Holding AB') RETURNING id, party_id"), {"c": s.company_id, "u": s.user_id}
      )
    ).one()
    await entry(session, s, "ingaende", "2020-01-10", share_class_id=cls, to_party_id=party, range_start=1, range_end=100)
    member = await insert_user(session)
    await insert_company_member(session, s.company_id, member, "member")
    teach = "UPDATE suppliers SET org_number = '556666-1012' WHERE id = :s"
    async with as_user(session, member):
      async with refused(session, "SHARE_REGISTER_HOLDER_ADMIN_ONLY"):
        await run(session, teach, s=supplier)
      await run(session, "UPDATE suppliers SET email = 'ek@example.com' WHERE id = :s", s=supplier)
    async with as_user(session, s.user_id):
      await run(session, teach, s=supplier)
    assert await scalar(session, "SELECT org_number FROM parties WHERE id = :p", p=party) == "5566661012"
    assert [(n[0], n[2]) for n in await notes(session, s)] == [("Ek Holding AB: organisationsnummer 5566661012 infört.", s.user_id)]


async def particulars(session: AsyncSession, s: Seeded, party: UUID, *, city: str | None, hmac: str | None) -> None:
  await run(
    session,
    "INSERT INTO party_person_private (party_id, company_id, personnummer_encrypted, personnummer_hmac, personnummer_masked, address_line1, city) "
    + "VALUES (:p, :c, :enc, :h, :m, :a, :city)",
    p=party,
    c=s.company_id,
    enc=b"\x01" if hmac else None,
    h=hmac,
    m="XXXXXXXX-1234" if hmac else None,
    a="Storgatan 1" if city else None,
    city=city,
  )


async def history(session: AsyncSession, party: UUID) -> list[tuple]:
  return await rows(
    session, "SELECT personnummer_masked, address_line1, city FROM party_person_private_history WHERE party_id = :p ORDER BY replaced_at", p=party
  )


class TestHolderParticulars:
  async def test_a_holders_replaced_address_and_identity_number_are_kept(self, session: AsyncSession) -> None:
    s, _cls, anna = await register_with_holder(session)
    await attach(session, "party_person_private", "party_person_private_keep_replaced")
    await particulars(session, s, anna, city="Lund", hmac="a" * 64)
    await run(session, "UPDATE party_person_private SET address_line1 = 'Nygatan 2', city = 'Malmö' WHERE party_id = :p", p=anna)
    assert await history(session, anna) == [("XXXXXXXX-1234", "Storgatan 1", "Lund")]
    await run(session, "UPDATE party_person_private SET city = 'Malmö', email = 'anna@example.com' WHERE party_id = :p", p=anna)
    assert len(await history(session, anna)) == 1

  async def test_filling_in_what_was_missing_and_somebody_the_aktiebok_does_not_name_keep_nothing(self, session: AsyncSession) -> None:
    s, _cls, anna = await register_with_holder(session)
    await attach(session, "party_person_private", "party_person_private_keep_replaced")
    await particulars(session, s, anna, city=None, hmac=None)
    await run(session, "UPDATE party_person_private SET address_line1 = 'Storgatan 1', city = 'Lund' WHERE party_id = :p", p=anna)
    assert await history(session, anna) == []
    board_member = await holder(session, s, "Bo Ek")
    await particulars(session, s, board_member, city="Lund", hmac=None)
    await run(session, "UPDATE party_person_private SET city = 'Malmö' WHERE party_id = :p", p=board_member)
    assert await history(session, board_member) == []


class TestShareClassChanges:
  async def test_a_change_of_what_the_aktiebok_says_about_the_shares_is_a_dated_note(self, session: AsyncSession) -> None:
    await aktiebok(session)
    await attach(session, "share_classes", "share_classes_note_change")
    s = await seed_company(session)
    cls, anna = await share_class(session, s), await holder(session, s, "Anna")
    await run(session, "UPDATE share_classes SET forbehall_hembud = true WHERE id = :k", k=cls)
    assert await notes(session, s) == []
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=100)
    await run(session, "UPDATE share_classes SET votes_per_share = 0.1, forbehall_hembud = false, forbehall_samtycke = true WHERE id = :k", k=cls)
    note = "Aktieslag A: röstvärdet ändrat från 1 till 0,1; samtyckesförbehåll (4 kap. 8 § ABL) infört; hembudsförbehåll (4 kap. 27 § ABL) borttaget."
    assert await notes(session, s) == [(note, await stockholm_today(session), None)]
    assert await state(session, s) == [(anna, 1, 100)]
    await run(session, "UPDATE share_classes SET name = 'Stamaktier', bolagsordning_reference = '§ 5' WHERE id = :k", k=cls)
    assert len(await notes(session, s)) == 1

  async def test_the_note_names_the_admin_who_made_the_change_and_an_avstamningsbolag_gets_none(self, session: AsyncSession) -> None:
    await aktiebok(session)
    await attach(session, "share_classes", "share_classes_note_change")
    s = await seed_company(session)
    cls, anna = await share_class(session, s), await holder(session, s, "Anna")
    await entry(session, s, "bildande", "2020-01-10", share_class_id=cls, to_party_id=anna, range_start=1, range_end=100)
    admin = await insert_user(session)
    await insert_company_member(session, s.company_id, admin, "admin")
    async with as_user(session, admin):
      await run(session, "UPDATE share_classes SET votes_per_share = 10 WHERE id = :k", k=cls)
    assert [(n[0], n[2]) for n in await notes(session, s)] == [("Aktieslag A: röstvärdet ändrat från 1 till 10.", admin)]
    await run(session, "INSERT INTO share_register_settings (company_id, is_avstamningsbolag) VALUES (:c, true)", c=s.company_id)
    await run(session, "UPDATE share_classes SET forbehall_forkop = true, forbehall_text = 'Ny lydelse' WHERE id = :k", k=cls)
    assert len(await notes(session, s)) == 1


async def signing_request(session: AsyncSession, s: Seeded) -> UUID:
  return await scalar(
    session,
    "INSERT INTO signing_requests (company_id, created_by, created_via, document_id, document_sha256, title, expires_at) "
    + "VALUES (:c, :u, 'app', :d, :h, 'Hyresavtal', now() + interval '30 days') RETURNING id",
    c=s.company_id,
    u=s.user_id,
    d=await insert_document(session, s, None),
    h="c" * 64,
  )


async def insert_signer(session: AsyncSession, s: Seeded, request: UUID, position: int = 1, *, company: UUID | None = None, slot: UUID | None = None) -> UUID:
  return await scalar(
    session,
    "INSERT INTO signing_request_signers (company_id, signing_request_id, position, name, email, annual_report_signature_id, token_hash) "
    + "VALUES (:c, :r, :p, :n, :e, :slot, :t) RETURNING id",
    c=company or s.company_id,
    r=request,
    p=position,
    n=f"Undertecknare {position}",
    e=f"signer-{position}@example.se",
    slot=slot,
    t=uuid4().hex * 2,
  )


SIGNED = "status = 'signed', signed_at = now(), bankid_given_name = 'Anna', bankid_surname = 'Andersson', user_visible_data = 'text'"
SIGNATURE = "bankid_personnummer_hash = :h, signature_xml = 'xml', ocsp_response = 'ocsp', bankid_session_id = 'sess'"


async def recording(session: AsyncSession, signer: UUID | None) -> None:
  """record_signing_signature's own flag: the signer it records."""
  await run(session, "SELECT set_config('gnubok.recording_signature', :v, true)", v=str(signer) if signer else "")


async def signers_table(session: AsyncSession) -> None:
  await attach(session, "signing_request_signers", "signing_signer_consistency", "signing_request_signers_guard")


async def private_table(session: AsyncSession) -> None:
  await attach(session, "signing_signer_private", "signing_private_consistency", "signing_signer_private_guard")


class TestSigningSigners:
  async def test_a_signer_starts_pending_in_its_requests_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await signers_table(session)
    request = await signing_request(session, s)
    for status in ("'signed', now(), NULL, 'Anna', 'Andersson', 'text'", "'declined', NULL, now(), NULL, NULL, NULL"):
      async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY: a signer is created pending") as r:
        await run(
          session,
          "INSERT INTO signing_request_signers (company_id, signing_request_id, position, name, token_hash, status, signed_at, declined_at, bankid_given_name, bankid_surname, user_visible_data) "
          + f"VALUES (:c, :r, 1, 'Anna', :t, {status})",
          c=s.company_id,
          r=request,
          t="d" * 64,
        )
      assert r.sqlstate == "23514"
    other = await seed_company(session)
    async with refused(session, "SIGNING_SIGNER_COMPANY_MISMATCH: a signer belongs to its request's company"):
      await insert_signer(session, s, request, company=other.company_id)
    async with refused(session, "SIGNING_SIGNER_SLOT_MISMATCH: an årsredovisning request has one slot per signer, other requests none"):
      await insert_signer(session, s, request, slot=uuid4())
    signer = await insert_signer(session, s, request)
    assert await scalar(session, "SELECT status FROM signing_request_signers WHERE id = :s", s=signer) == "pending"

  async def test_who_a_signer_is_never_changes_and_only_the_signature_rpc_signs(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await signers_table(session)
    request = await signing_request(session, s)
    signer = await insert_signer(session, s, request)
    updated = await session.execute(
      text("UPDATE signing_request_signers SET token_hash = :t, poll_lease_until = now(), email = 'ny@example.se', last_reminded_at = now() WHERE id = :s"),
      {"t": "e" * 64, "s": signer},
    )
    assert updated.rowcount == 1
    for change in ("name = 'Någon annan'", "position = 7", "lock_kind = 'personnummer'", "role_label = 'VD'", "signing_request_id = gen_random_uuid()"):
      async with refused(session, "SIGNING_SIGNER_FROZEN: who a signer is never changes") as r:
        await run(session, f"UPDATE signing_request_signers SET {change} WHERE id = :s", s=signer)
      assert r.sqlstate == "23001"
    sign = f"UPDATE signing_request_signers SET {SIGNED} WHERE id = :s"
    async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY: a signature is recorded through record_signing_signature"):
      await run(session, sign, s=signer)
    await recording(session, await insert_signer(session, s, request, 2))
    async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY"):
      await run(session, sign, s=signer)
    await recording(session, signer)
    await run(session, sign, s=signer)
    await recording(session, None)
    assert await scalar(session, "SELECT status FROM signing_request_signers WHERE id = :s", s=signer) == "signed"
    for change in ("email = 'annan@example.se'", "last_error_code = 'X'", "bankid_given_name = 'Annan'"):
      async with refused(session, "SIGNING_SIGNER_FINAL: a signed or declined signer never changes"):
        await run(session, f"UPDATE signing_request_signers SET {change} WHERE id = :s", s=signer)
    async with refused(session, "SIGNING_SIGNER_FROZEN"):
      await run(session, "UPDATE signing_request_signers SET name = 'Annan' WHERE id = :s", s=signer)

  async def test_sanctioned_signs_the_one_signer_it_names_and_closes_after_itself(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await signers_table(session)
    await private_table(session)
    request = await signing_request(session, s)
    signer, other = await insert_signer(session, s, request), await insert_signer(session, s, request, 2)
    sign = f"UPDATE signing_request_signers SET {SIGNED} WHERE id = :s"
    keep = f"INSERT INTO signing_signer_private (signer_id, company_id) VALUES (:s, :c) ON CONFLICT (signer_id) DO UPDATE SET {SIGNATURE}"
    for signer_id in (signer, other):
      await run(session, "INSERT INTO signing_signer_private (signer_id, company_id) VALUES (:s, :c)", s=signer_id, c=s.company_id)
    async with sanctioned(session, recording_signature=signer):
      for statement, params in ((sign, {}), (keep, {"c": s.company_id, "h": "a" * 64})):
        async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY"):
          await run(session, statement, s=other, **params)
        await run(session, statement, s=signer, **params)
    assert await scalar(session, "SELECT status FROM signing_request_signers WHERE id = :s", s=signer) == "signed"
    assert not await scalar(session, "SELECT current_setting('gnubok.recording_signature', true)")

  async def test_a_signed_signer_is_never_deleted_outside_the_sandbox_teardown(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await signers_table(session)
    request = await signing_request(session, s)
    signed, pending = await insert_signer(session, s, request), await insert_signer(session, s, request, 2)
    await recording(session, signed)
    await run(session, f"UPDATE signing_request_signers SET {SIGNED} WHERE id = :s", s=signed)
    async with refused(session, "SIGNING_SIGNER_DELETE_BLOCKED: a signature is evidence and is never deleted") as r:
      await run(session, "DELETE FROM signing_request_signers WHERE id = :s", s=signed)
    assert r.sqlstate == "23001"
    await run(session, "DELETE FROM signing_request_signers WHERE id = :s", s=pending)
    await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")
    async with refused(session, "SIGNING_SIGNER_DELETE_BLOCKED"):
      await run(session, "DELETE FROM signing_request_signers WHERE id = :s", s=signed)
    await run(
      session, "INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)", c=s.company_id, u=s.user_id
    )
    await run(session, "DELETE FROM signing_request_signers WHERE id = :s", s=signed)
    assert await scalar(session, "SELECT count(*) FROM signing_request_signers WHERE signing_request_id = :r", r=request) == 0


class TestSigningPrivate:
  async def test_private_signer_data_belongs_to_its_signers_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await private_table(session)
    signer = await insert_signer(session, s, await signing_request(session, s))
    other = await seed_company(session)
    async with refused(session, "SIGNING_SIGNER_COMPANY_MISMATCH: private signer data belongs to its signer's company") as r:
      await run(session, "INSERT INTO signing_signer_private (signer_id, company_id) VALUES (:s, :c)", s=signer, c=other.company_id)
    assert r.sqlstate == "23514"
    await run(session, "INSERT INTO signing_signer_private (signer_id, company_id) VALUES (:s, :c)", s=signer, c=s.company_id)
    async with refused(session, "SIGNING_SIGNER_FROZEN: private signer data stays with its signer"):
      await run(session, "UPDATE signing_signer_private SET company_id = :c WHERE signer_id = :s", s=signer, c=other.company_id)

  async def test_only_the_signature_rpc_writes_a_signature_and_a_recorded_one_never_changes(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await private_table(session)
    request = await signing_request(session, s)
    inserted, updated = await insert_signer(session, s, request), await insert_signer(session, s, request, 2)
    insert = (
      "INSERT INTO signing_signer_private (signer_id, company_id, bankid_personnummer_hash, signature_xml, ocsp_response, bankid_session_id) "
      + "VALUES (:s, :c, :h, 'xml', 'ocsp', 'sess')"
    )
    async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY: a signature is recorded through record_signing_signature") as r:
      await run(session, insert, s=inserted, c=s.company_id, h="f" * 64)
    assert r.sqlstate == "23001"
    await run(
      session,
      "INSERT INTO signing_signer_private (signer_id, company_id, lock_personnummer_hash, lock_personnummer_encrypted) VALUES (:s, :c, :h, '\\x0102'::bytea)",
      s=updated,
      c=s.company_id,
      h="f" * 64,
    )
    sign = f"UPDATE signing_signer_private SET {SIGNATURE} WHERE signer_id = :s"
    async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY"):
      await run(session, sign, s=updated, h="f" * 64)
    await recording(session, inserted)
    async with refused(session, "SIGNING_SIGNATURE_RPC_ONLY"):
      await run(session, sign, s=updated, h="f" * 64)
    await run(session, insert, s=inserted, c=s.company_id, h="f" * 64)
    await recording(session, updated)
    await run(session, sign, s=updated, h="f" * 64)
    await recording(session, None)
    for change in ("ocsp_response = 'annan'", "personnummer_masked = 'XXXXXXXX-1234'", "lock_personnummer_encrypted = NULL"):
      async with refused(session, "SIGNING_SIGNER_FINAL: a recorded signature never changes"):
        await run(session, f"UPDATE signing_signer_private SET {change} WHERE signer_id = :s", s=updated)

  async def test_a_recorded_signature_is_never_deleted_outside_the_sandbox_teardown(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await private_table(session)
    request = await signing_request(session, s)
    signed, locked = await insert_signer(session, s, request), await insert_signer(session, s, request, 2)
    await recording(session, signed)
    await run(
      session,
      "INSERT INTO signing_signer_private (signer_id, company_id, bankid_personnummer_hash, signature_xml, ocsp_response, bankid_session_id) VALUES (:s, :c, :h, 'xml', 'ocsp', 'sess')",
      s=signed,
      c=s.company_id,
      h="f" * 64,
    )
    await run(session, "INSERT INTO signing_signer_private (signer_id, company_id) VALUES (:s, :c)", s=locked, c=s.company_id)
    async with refused(session, "SIGNING_SIGNATURE_DELETE_BLOCKED: a signature is evidence and is never deleted") as r:
      await run(session, "DELETE FROM signing_signer_private WHERE signer_id = :s", s=signed)
    assert r.sqlstate == "23001"
    await run(session, "DELETE FROM signing_signer_private WHERE signer_id = :s", s=locked)
    await sandbox_teardown(session, s)
    await run(session, "DELETE FROM signing_signer_private WHERE signer_id = :s", s=signed)
    assert await scalar(session, "SELECT count(*) FROM signing_signer_private WHERE company_id = :c", c=s.company_id) == 0


async def sandbox_teardown(session: AsyncSession, s: Seeded) -> None:
  await run(
    session, "INSERT INTO company_settings (company_id, user_id, entity_type, is_sandbox) VALUES (:c, :u, 'aktiebolag', true)", c=s.company_id, u=s.user_id
  )
  await run(session, "SELECT set_config('gnubok.sandbox_cleanup', 'true', true)")


class TestSigningAudit:
  async def test_the_signers_trail_leaves_the_link_session_and_lease_out(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "signing_request_signers", "audit_signing_request_signers")
    signer = await insert_signer(session, s, await signing_request(session, s))
    audit = "SELECT action, old_state, new_state, actor_type, description FROM audit_log WHERE table_name = 'signing_request_signers' AND record_id = :s ORDER BY created_at, xmin::text::bigint"
    inserted = await rows(session, audit, s=signer)
    assert [(a, old, t, d) for a, old, _new, t, d in inserted] == [("INSERT", None, "user", "Created signing_request_signers record")]
    new_state = inserted[0][2]
    assert {"token_hash", "bankid_session_id", "poll_lease_until", "updated_at"}.isdisjoint(new_state)
    assert (new_state["id"], new_state["status"]) == (str(signer), "pending")
    await run(session, "UPDATE signing_request_signers SET poll_lease_until = now() + interval '10 seconds' WHERE id = :s", s=signer)
    await run(session, "UPDATE signing_request_signers SET token_hash = :t WHERE id = :s", t="e" * 64, s=signer)
    assert len(await rows(session, audit, s=signer)) == 1
    await run(session, "UPDATE signing_request_signers SET last_error_code = 'SIGNING_NAME_MISMATCH' WHERE id = :s", s=signer)
    updated = await rows(session, audit, s=signer)
    assert [u[0] for u in updated] == ["INSERT", "UPDATE"]
    assert updated[1][2]["last_error_code"] == "SIGNING_NAME_MISMATCH" and "token_hash" not in updated[1][1]

  async def test_a_signed_in_user_is_named_and_the_sandbox_teardown_leaves_no_trail(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "signing_request_signers", "audit_signing_request_signers")
    request = await signing_request(session, s)
    async with as_user(session, s.user_id):
      signer = await insert_signer(session, s, request)
    assert await rows(
      session, "SELECT user_id, actor_id, company_id FROM audit_log WHERE table_name = 'signing_request_signers' AND record_id = :s", s=signer
    ) == [(s.user_id, s.user_id, s.company_id)]
    await sandbox_teardown(session, s)
    await run(session, "DELETE FROM signing_request_signers WHERE id = :s", s=signer)
    assert await scalar(session, "SELECT count(*) FROM audit_log WHERE table_name = 'signing_request_signers' AND record_id = :s", s=signer) == 1


async def insert_employee(session: AsyncSession, s: Seeded, first: str) -> UUID:
  return await scalar(
    session,
    "INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4, employment_start, clearing_number, bank_account_number) "
    + "VALUES (:c, :u, :f, 'Testsson', :p, '0000', '2026-01-01', '6000', '123456789') RETURNING id",
    c=s.company_id,
    u=s.user_id,
    f=first,
    p=f"enc-{uuid4()}",
  )


async def insert_run(session: AsyncSession, s: Seeded, status: str, roster: dict[UUID, tuple], corrects: UUID | None = None, *, month: int = 10) -> UUID:
  """A run with its roster of (net, tax[, tax override]) per employee, as salary-correction-pays-difference.pg.test.ts seeds it."""
  run_id = await scalar(
    session,
    "INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, status, is_correction, corrects_run_id) "
    + "VALUES (:c, :u, 2026, :m, '2026-10-25', :st, :corr, :prev) RETURNING id",
    c=s.company_id,
    m=month,
    u=s.user_id,
    st=status,
    corr=corrects is not None,
    prev=corrects,
  )
  for employee, (net, tax, *override) in roster.items():
    await run(
      session,
      "INSERT INTO salary_run_employees (salary_run_id, employee_id, company_id, salary_type, monthly_salary, employment_degree, gross_salary, net_salary, "
      + "tax_withheld, tax_withheld_override, override_reason) VALUES (:r, :e, :c, 'monthly', 35000, 100, 35000, CAST(:n AS numeric), CAST(:t AS numeric), "
      + "CAST(:o AS numeric), :why)",
      r=run_id,
      e=employee,
      c=s.company_id,
      n=str(net),
      t=str(tax),
      o=str(override[0]) if override else None,
      why="Jämkning" if override else None,
    )
  return run_id


async def payables(session: AsyncSession, s: Seeded, run_id: UUID) -> dict[UUID, tuple]:
  result = await rows(
    session,
    "SELECT employee_id, effective_net::text, paid_before::text, payable::text FROM public.salary_run_payable_amounts(:c, :r)",
    c=s.company_id,
    r=run_id,
  )
  return {r[0]: tuple(r[1:]) for r in result}


async def cash_account(session: AsyncSession, s: Seeded) -> UUID:
  existing = await scalar(session, "SELECT id FROM cash_accounts WHERE company_id = :c AND ledger_account = '1930'", c=s.company_id)
  return existing or await insert_cash_account(session, s.company_id, "1930")


async def salary_order(session: AsyncSession, s: Seeded, run_id: UUID, employee: UUID, *, status: str = "draft", amount: int = 100) -> UUID:
  return await scalar(
    session,
    "INSERT INTO payment_orders (company_id, user_id, purpose, salary_run_id, employee_id, amount, requested_execution_date, cash_account_id, debtor_snapshot, "
    + "payee_type, payee_clearing, payee_account, payee_name, payee_source, reference_type, reference, idempotency_key, status, provider) "
    + "VALUES (:c, :u, 'salary', :r, :e, :a, '2026-10-27', :ca, '{}'::jsonb, 'bank_account', '83279', '1234567890', 'Anna Andersson', 'employee', 'message', "
    + "'Lön 2026-10', :k, :st, CASE WHEN :st IN ('draft', 'approved') THEN NULL ELSE 'open_payments' END) RETURNING id",
    c=s.company_id,
    u=s.user_id,
    r=run_id,
    e=employee,
    a=amount,
    ca=await cash_account(session, s),
    k=str(uuid4()),
    st=status,
  )


async def execute(session: AsyncSession, order: UUID) -> None:
  # draft -> approved -> submitted -> executed, the walk enforce_payment_order_lifecycle allows.
  await run(session, "UPDATE payment_orders SET status = 'approved' WHERE id = :o", o=order)
  await run(session, "UPDATE payment_orders SET status = 'submitted', provider = 'open_payments' WHERE id = :o", o=order)
  await run(session, "UPDATE payment_orders SET status = 'executed', executed_at = now() WHERE id = :o", o=order)


async def run_status(session: AsyncSession, run_id: UUID) -> tuple:
  return tuple((await session.execute(text("SELECT status, paid_at IS NOT NULL FROM salary_runs WHERE id = :r"), {"r": run_id})).one())


class TestSalaryPayable:
  async def test_an_ordinary_run_pays_its_effective_net(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna, bertil, cecilia = [await insert_employee(session, s, n) for n in ("Anna", "Bertil", "Cecilia")]
    run_id = await insert_run(session, s, "approved", {anna: (28291, 6709), bertil: (27866, 7134, 7000), cecilia: (0, 0)})
    assert await payables(session, s, run_id) == {
      anna: ("28291.00", "0", "28291.00"),
      bertil: ("28000.00", "0", "28000.00"),
      cecilia: ("0.00", "0", "0.00"),
    }

  async def test_a_correction_pays_the_difference(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna, bertil, cecilia, david = [await insert_employee(session, s, n) for n in ("Anna", "Bertil", "Cecilia", "David")]
    original = await insert_run(session, s, "corrected", {anna: (28291, 6709), bertil: (27866, 7134, 7000), cecilia: (20000, 5000)})
    correction = await insert_run(session, s, "approved", {anna: ("29491.5", 6709), bertil: (27866, 7134, 7000), david: (15000, 3000)}, original)
    assert await payables(session, s, correction) == {
      anna: ("29491.50", "28291.00", "1200.50"),
      bertil: ("28000.00", "28000.00", "0.00"),
      david: ("15000.00", "0", "15000.00"),
      cecilia: ("0", "20000.00", "-20000.00"),
    }

  async def test_a_chain_counts_the_most_it_paid_and_a_run_corrected_outside_the_company_pays_nothing(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    anna, bertil = await insert_employee(session, s, "Anna"), await insert_employee(session, s, "Bertil")
    original = await insert_run(session, s, "corrected", {anna: (30000, 9000), bertil: (28000, 7000)})
    first = await insert_run(session, s, "corrected", {anna: (31000, 9000), bertil: (27000, 7000)}, original)
    second = await insert_run(session, s, "approved", {anna: (31500, 9000), bertil: (28100, 7000)}, first)
    result = await payables(session, s, second)
    assert result[anna] == ("31500.00", "31000.00", "500.00")
    assert result[bertil] == ("28100.00", "28000.00", "100.00")

    other = await seed_company(session)
    foreign = await insert_run(session, other, "corrected", {})
    guess = await insert_run(session, s, "approved", {anna: (30000, 9000)}, foreign, month=11)
    assert await payables(session, s, guess) == {anna: ("30000.00", "0", None)}


async def payroll(session: AsyncSession, status: str = "approved") -> tuple[Seeded, UUID, UUID, UUID]:
  s = await seed_company(session)
  anna, bertil = await insert_employee(session, s, "Anna"), await insert_employee(session, s, "Bertil")
  return s, await insert_run(session, s, status, {anna: (28291, 6709), bertil: (27866, 7134, 7000)}), anna, bertil


class TestSalaryBankPayments:
  async def test_an_approved_run_is_paid_once_every_payout_is_executed(self, session: AsyncSession) -> None:
    await attach(session, "payment_orders", "salary_run_paid_by_bank")
    s, run_id, anna, bertil = await payroll(session)
    first, second = await salary_order(session, s, run_id, anna), await salary_order(session, s, run_id, bertil)
    await execute(session, first)
    assert await run_status(session, run_id) == ("approved", False)
    await execute(session, second)
    assert await run_status(session, run_id) == ("paid", True)

  async def test_a_booked_run_stays_as_it_is(self, session: AsyncSession) -> None:
    await attach(session, "payment_orders", "salary_run_paid_by_bank")
    s, run_id, anna, bertil = await payroll(session, "booked")
    for employee in (anna, bertil):
      await execute(session, await salary_order(session, s, run_id, employee))
    assert await run_status(session, run_id) == ("booked", False)

  async def test_a_run_is_not_taken_back_while_a_payment_is_approved_at_the_bank_or_executed(self, session: AsyncSession) -> None:
    await attach(session, "salary_runs", "salary_run_recall_guard_bank_payments")
    s, run_id, anna, bertil = await payroll(session)
    await salary_order(session, s, run_id, anna, status="approved")
    await salary_order(session, s, run_id, bertil)
    async with refused(session, re.escape(f"salary run {run_id} has 1 bank payment(s) approved, at the bank or executed")) as r:
      await run(session, "UPDATE salary_runs SET status = 'review' WHERE id = :r", r=run_id)
    assert r.sqlstate == "23514"
    assert await scalar(session, "SELECT count(*) FROM payment_orders WHERE salary_run_id = :r AND status = 'draft'", r=run_id) == 1

  async def test_taking_a_run_back_cancels_its_drafts(self, session: AsyncSession) -> None:
    await attach(session, "salary_runs", "salary_run_recall_guard_bank_payments")
    s, run_id, anna, bertil = await payroll(session)
    orders = [await salary_order(session, s, run_id, anna), await salary_order(session, s, run_id, bertil)]
    async with as_user(session, s.user_id):
      await run(session, "UPDATE salary_runs SET status = 'review' WHERE id = :r", r=run_id)
    assert await rows(session, "SELECT DISTINCT status, cancelled_by FROM payment_orders WHERE salary_run_id = :r", r=run_id) == [("cancelled", s.user_id)]
    events = "SELECT event_type, from_status, to_status, actor_user_id, detail FROM payment_order_events WHERE payment_order_id = ANY(:o)"
    assert await rows(session, events, o=orders) == [("cancelled", "draft", "cancelled", s.user_id, {"reason": "salary_run_recalled"})] * 2
    await run(session, "UPDATE salary_runs SET status = 'approved' WHERE id = :r", r=run_id)
    await run(session, "UPDATE salary_runs SET status = 'draft' WHERE id = :r", r=run_id)
    assert await scalar(session, "SELECT count(*) FROM payment_order_events WHERE payment_order_id = ANY(:o)", o=orders) == 2

  async def test_a_payment_file_is_refused_while_a_bank_payment_of_the_run_is_live(self, session: AsyncSession) -> None:
    await attach(session, "salary_payment_files", "refuse_salary_payment_file_in_bank_payment")
    s, run_id, anna, bertil = await payroll(session)
    orders = [await salary_order(session, s, run_id, anna), await salary_order(session, s, run_id, bertil)]
    archive = (
      "INSERT INTO salary_payment_files (company_id, salary_run_id, user_id, format, filename, content_type, charset, content, sha256, byte_size, "
      + "payment_date, employee_count, total_amount) VALUES (:c, :r, :u, 'pain001', 'lon_2026-10.xml', 'application/xml', 'utf-8', '<x/>', :h, 4, "
      + "'2026-10-25', 2, 56291)"
    )
    async with refused(session, re.escape(f"salary run {run_id} is paid through the bank: a payment file would pay it a second time")) as r:
      await run(session, archive, c=s.company_id, r=run_id, u=s.user_id, h="a" * 64)
    assert r.sqlstate == "23514"
    await run(session, "UPDATE payment_orders SET status = 'cancelled', cancelled_at = now() WHERE id = ANY(:o)", o=orders)
    await run(session, archive, c=s.company_id, r=run_id, u=s.user_id, h="a" * 64)


class TestSupplierPaymentBatches:
  async def test_an_invoice_with_an_open_bank_payment_gets_no_batch_item(self, session: AsyncSession) -> None:
    await attach(session, "supplier_payment_batch_items", "refuse_batch_item_for_invoice_in_payment")
    item = (
      "INSERT INTO supplier_payment_batch_items (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name, reference_type, reference) "
      + "VALUES (:b, :c, :i, 1000, '2026-06-30', 'bankgiro', '1234567', 'Lev AB', 'invoice_number', 'LF-1')"
    )

    async def books(status: str) -> tuple[Seeded, UUID, UUID, UUID]:
      # One company per order status: enforce_payment_order_lifecycle keeps an order from moving between them freely.
      s = await seed_company(session)
      invoice, order = await supplier_invoice_order(session, s, status=status)
      batch = await scalar(
        session,
        "INSERT INTO supplier_payment_batches (company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot) VALUES (:c, :u, 'pain001', 1000, 1, 'MSG-1', '{}') RETURNING id",
        c=s.company_id,
        u=s.user_id,
      )
      return s, invoice, order, batch

    for status in ("executed", "draft", "awaiting_signature"):
      s, invoice, _order, batch = await books(status)
      async with refused(session, re.escape(f"supplier invoice {invoice} already has an open bank payment")) as r:
        await run(session, item, b=batch, c=s.company_id, i=invoice)
      assert r.sqlstate == "23514"
    s, invoice, order, batch = await books("draft")
    await run(session, "UPDATE payment_orders SET status = 'cancelled' WHERE id = :o", o=order)
    await run(session, item, b=batch, c=s.company_id, i=invoice)


async def pos_day(session: AsyncSession, s: Seeded, connection: UUID, business_date: str) -> UUID:
  return await scalar(
    session,
    "INSERT INTO pos_sales_days (company_id, connection_id, business_date, status, gross, net, vat, day, raw_body, raw_content_type, raw_sha256, fetched_at) "
    + "VALUES (:c, :k, :d, 'ready', 112, 100, 12, jsonb_build_object('businessDate', CAST(:d AS date)), '{\"receipts\":[]}', 'application/json', repeat('a', 64), now()) "
    + "RETURNING id",
    c=s.company_id,
    k=connection,
    d=date.fromisoformat(business_date),
  )


async def pos_voucher(session: AsyncSession, s: Seeded, day: UUID, number: int) -> UUID:
  return await insert_posted_journal_entry(
    session,
    s,
    voucher_number=number,
    entry_date=date(2026, 9, 30),
    source_type="pos_daily_sales",
    source_id=day,
    lines=(Line("1686", debit_amount=112), Line("3002", credit_amount=100), Line("2621", credit_amount=12)),
  )


class TestPosSalesDays:
  async def test_a_booked_day_keeps_what_it_was_booked_from_and_its_review_fields_move(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "pos_sales_days", "pos_sales_days_freeze_booked")
    connection = await scalar(
      session,
      "INSERT INTO pos_connections (company_id, provider, provider_name, venue_ref, venue_name, connection_handle, status, sync_from) "
      + "VALUES (:c, 'heynow', 'Heynow', 'venue-1', 'Restaurang Test', :h, 'active', '2026-09-30') RETURNING id",
      c=s.company_id,
      h="pos_" + "x" * 40,
    )
    day = await pos_day(session, s, connection, "2026-09-30")
    await run(session, "UPDATE pos_sales_days SET gross = 113, vat = 13 WHERE id = :d", d=day)
    await run(session, "UPDATE pos_sales_days SET gross = 112, vat = 12 WHERE id = :d", d=day)
    voucher = await pos_voucher(session, s, day, 1)
    await run(
      session,
      "UPDATE pos_sales_days SET journal_entry_id = :e, status = 'booked', booked_at = now(), booked_by = :u WHERE id = :d",
      e=voucher,
      u=s.user_id,
      d=day,
    )
    for change in (
      "day = '{\"businessDate\": \"2026-09-30\", \"changed\": true}'",
      "raw_body = '{\"receipts\": [1]}'",
      "raw_sha256 = repeat('b', 64)",
      "gross = 999",
      "net = 1",
      "vat = 1",
      "tips = 5",
      "tenders = '[{\"kind\": \"cash\"}]'",
      "vat_groups = '[{\"ratePercent\": 12}]'",
      "business_date = '2026-09-29'",
    ):
      async with refused(session, re.escape(f"pos_sales_days {day} is booked: its day and archived answer cannot change")) as r:
        await run(session, f"UPDATE pos_sales_days SET {change} WHERE id = :d", d=day)
      assert r.sqlstate == "23514"
    await run(
      session,
      "UPDATE pos_sales_days SET changed_after_booking = true, latest_raw_sha256 = repeat('c', 64), latest_fetched_at = now(), fetch_count = fetch_count + 1, review_reasons = '[]' WHERE id = :d",
      d=day,
    )
    assert await rows(session, "SELECT gross, raw_sha256, changed_after_booking, journal_entry_id FROM pos_sales_days WHERE id = :d", d=day) == [
      (112, "a" * 64, True, voucher)
    ]
    other = await pos_voucher(session, s, await pos_day(session, s, connection, "2026-09-27"), 2)
    async with refused(session, re.escape(f"pos_sales_days {day} is already linked to a verifikat")):
      await run(session, "UPDATE pos_sales_days SET journal_entry_id = :e WHERE id = :d", e=other, d=day)
    async with refused(session, re.escape(f"pos_sales_days {day} points at a posted verifikat: correct it with storno, never by unlinking")):
      await run(session, "UPDATE pos_sales_days SET journal_entry_id = NULL WHERE id = :d", d=day)

    claimed = await pos_day(session, s, connection, "2026-09-26")
    draft = await insert_draft_journal_entry(session, s, source_type="pos_daily_sales", source_id=claimed)
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = :e WHERE id = :d", e=draft, d=claimed)
    await run(session, "UPDATE pos_sales_days SET journal_entry_id = NULL WHERE id = :d", d=claimed)
    assert await scalar(session, "SELECT journal_entry_id FROM pos_sales_days WHERE id = :d", d=claimed) is None


async def building(session: AsyncSession, s: Seeded, *, cost: int = 1000000, acquired: str = "2020-01-01") -> UUID:
  return await scalar(
    session,
    "INSERT INTO assets (user_id, company_id, name, category, acquisition_date, acquisition_cost, salvage_value, useful_life_months, depreciation_method, "
    + "bas_asset_account, bas_accumulated_account, bas_expense_account) VALUES (:u, :c, 'Kontorshus', 'building', :d, :cost, 0, 600, 'linear', '1110', '1119', '7821') "
    + "RETURNING id",
    u=s.user_id,
    c=s.company_id,
    d=date.fromisoformat(acquired),
    cost=cost,
  )


async def applies_from(session: AsyncSession, asset: UUID) -> date | None:
  return await scalar(session, "SELECT tax_plan_applies_from FROM assets WHERE id = :a", a=asset)


class TestAssetTaxPlan:
  async def test_the_plan_reaches_every_year_while_none_is_closed_and_only_the_open_ones_after(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "assets", "set_asset_tax_plan_applies_from")
    asset = await building(session, s)
    rate = "UPDATE assets SET tax_depreciation_rate = :r WHERE id = :a"
    await run(session, rate, r=2, a=asset)
    assert await applies_from(session, asset) == date(2020, 1, 1)
    await run(session, rate, r=None, a=asset)
    assert await applies_from(session, asset) is None
    await insert_fiscal_period(session, s.user_id, s.company_id, is_closed=True, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await run(session, rate, r=2, a=asset)
    assert await applies_from(session, asset) == date(2026, 1, 1)

  async def test_the_plan_is_fixed_once_a_year_it_reached_is_closed_and_the_date_is_never_the_callers(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "assets", "set_asset_tax_plan_applies_from")
    asset = await building(session, s)
    rate = "UPDATE assets SET tax_depreciation_rate = :r WHERE id = :a"
    await run(session, rate, r=2, a=asset)
    await run(session, "UPDATE assets SET tax_plan_applies_from = '2030-01-01' WHERE id = :a", a=asset)
    assert await applies_from(session, asset) == date(2020, 1, 1)
    await run(session, "UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p", p=s.fiscal_period_id)
    for value in (3, None):
      async with refused(session, "TAX_PLAN_USED_BY_CLOSED_YEAR") as r:
        await run(session, rate, r=value, a=asset)
      assert r.sqlstate == "PT409"
    await run(session, "UPDATE assets SET name = 'Kontorshuset' WHERE id = :a", a=asset)
    assert await applies_from(session, asset) == date(2020, 1, 1)


async def component(
  session: AsyncSession, s: Seeded, asset: UUID, name: str, cost: int, life: int | None, *, opening: int = 0, opened: str | None = None, sort: int = 0
) -> UUID:
  return await scalar(
    session,
    "INSERT INTO asset_components (user_id, company_id, asset_id, name, cost, useful_life_months, salvage_value, acquisition_date, "
    + "opening_accumulated_depreciation, opening_depreciation_date, sort_order) VALUES (:u, :c, :a, :n, :cost, :life, 0, '2026-01-01', :o, :od, :sort) RETURNING id",
    u=s.user_id,
    c=s.company_id,
    a=asset,
    n=name,
    cost=cost,
    life=life,
    o=opening,
    od=opened and date.fromisoformat(opened),
    sort=sort,
  )


async def projection(session: AsyncSession, asset: UUID) -> tuple:
  row = (
    await session.execute(
      text("SELECT acquisition_cost, salvage_value, opening_accumulated_depreciation, opening_depreciation_date, k3_components FROM assets WHERE id = :a"),
      {"a": asset},
    )
  ).one()
  return (row[0], row[1], row[2], row[3], None if row[4] is None else [(c["name"], c["cost"]) for c in row[4]])


class TestAssetComponents:
  async def test_the_asset_row_sums_its_active_components(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_components", "sync_asset_components_projection")
    asset = await building(session, s, cost=1, acquired="2026-01-01")
    stomme = await component(session, s, asset, "Stomme", 600000, 1200, opening=60000, opened="2026-06-30")
    mark = await component(session, s, asset, "Mark", 400000, None, sort=1)
    assert await projection(session, asset) == (1000000, 0, 60000, date(2026, 6, 30), [("Stomme", 600000), ("Mark", 400000)])
    await run(session, "UPDATE asset_components SET cost = 500000 WHERE id = :k", k=mark)
    assert (await projection(session, asset))[0] == 1100000
    await run(session, "DELETE FROM asset_components WHERE id = ANY(:k)", k=[stomme, mark])
    assert await projection(session, asset) == (1100000, 0, 60000, date(2026, 6, 30), None)

  async def test_the_backfill_writes_the_projection_itself(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await attach(session, "asset_components", "sync_asset_components_projection")
    asset = await building(session, s, cost=1, acquired="2026-01-01")
    await run(session, "SELECT set_config('gnubok.asset_components_backfill', 'on', true)")
    await component(session, s, asset, "Stomme", 600000, 1200)
    assert await projection(session, asset) == (1, 0, 0, None, None)


async def delivery_event(session: AsyncSession, s: Seeded, event_type: str, days_ago: int) -> int:
  return await scalar(
    session,
    "INSERT INTO event_log (user_id, company_id, event_type, data, created_at) VALUES (:u, :c, :t, '{}', now() - make_interval(days => :d)) RETURNING sequence",
    u=s.user_id,
    c=s.company_id,
    t=event_type,
    d=days_ago,
  )


async def present(session: AsyncSession, sequences: list[int]) -> list[int]:
  return [r[0] for r in await rows(session, "SELECT sequence FROM event_log WHERE sequence = ANY(:s) ORDER BY sequence", s=sequences)]


PRUNE = "SELECT public.prune_delivery_events(now() - interval '30 days', :n)"


class TestPruneDeliveryEvents:
  async def test_old_delivery_events_go_and_telemetry_and_recent_events_stay(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    old, recent = await delivery_event(session, s, "test.delivered", 40), await delivery_event(session, s, "test.delivered", 5)
    tool, feedback = await delivery_event(session, s, "mcp.tool_called", 40), await delivery_event(session, s, "agent.feedback", 40)
    assert await scalar(session, PRUNE, n=20000) >= 1
    assert await present(session, [old, recent, tool, feedback]) == [recent, tool, feedback]

  async def test_at_most_the_limit_goes_per_call(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    while await scalar(session, PRUNE, n=1000) == 1000:
      pass
    batch = [await delivery_event(session, s, "test.batched", 50), await delivery_event(session, s, "test.batched", 50)]
    assert await scalar(session, PRUNE, n=1) == 1
    assert len(await present(session, batch)) == 1
    assert await scalar(session, PRUNE, n=1) == 1
    assert await present(session, batch) == []
    assert await scalar(session, PRUNE, n=1) == 0

  async def test_a_cutoff_less_than_a_day_old_and_a_limit_out_of_range_are_refused(self, session: AsyncSession) -> None:
    async with refused(session, "p_before must be at least a day in the past") as r:
      await run(session, "SELECT public.prune_delivery_events(now())")
    assert r.sqlstate == "22023"
    for limit in (0, 100001):
      async with refused(session, "p_limit must be between 1 and 100000"):
        await scalar(session, PRUNE, n=limit)


async def outbox(session: AsyncSession, days_ago: int, deliveries: dict[str, str]) -> int:
  event = await scalar(
    session,
    "INSERT INTO event_outbox (event_type, payload, created_at) VALUES ('test.pruned', '{}', now() - make_interval(days => :d)) RETURNING id",
    d=days_ago,
  )
  for consumer, status in deliveries.items():
    await run(
      session,
      "INSERT INTO event_deliveries (outbox_id, consumer_id, status, done_at) VALUES (:o, :k, :st, CASE WHEN :st = 'done' THEN now() END)",
      o=event,
      k=consumer,
      st=status,
    )
  return event


class TestPruneEventOutbox:
  async def test_finished_events_go_after_7_days_and_dead_ones_after_30_never_owed_work(self, session: AsyncSession) -> None:
    done_old = await outbox(session, 8, {"webhooks": "done"})
    done_recent = await outbox(session, 2, {"webhooks": "done"})
    pending_old = await outbox(session, 40, {"webhooks": "pending"})
    dead_recent = await outbox(session, 10, {"webhooks": "done", "attest-notify": "dead"})
    dead_old = await outbox(session, 31, {"webhooks": "done", "attest-notify": "dead"})
    ours = [done_old, done_recent, pending_old, dead_recent, dead_old]
    assert await scalar(session, "SELECT public.prune_event_outbox()") >= 2
    assert [r[0] for r in await rows(session, "SELECT id FROM event_outbox WHERE id = ANY(:o) ORDER BY id", o=ours)] == [done_recent, pending_old, dead_recent]
    assert await scalar(session, "SELECT count(*) FROM event_deliveries WHERE outbox_id = ANY(:o)", o=[done_old, dead_old]) == 0

  async def test_a_retention_under_an_hour_and_a_limit_out_of_range_are_refused(self, session: AsyncSession) -> None:
    for call in ("prune_event_outbox(interval '59 minutes')", "prune_event_outbox(interval '7 days', interval '6 days')"):
      async with refused(session, "retention must be at least one hour, dead at least as long as done") as r:
        await run(session, f"SELECT public.{call}")
      assert r.sqlstate == "22023"
    for limit in (0, 100001):
      async with refused(session, "p_limit must be between 1 and 100000"):
        await run(session, "SELECT public.prune_event_outbox(p_limit => :n)", n=limit)
