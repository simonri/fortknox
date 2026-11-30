# ruff: noqa: E501 (the SQL statements are kept on single lines)
"""The SQL functions revision 0010_platform_schema_05 keeps, and the Python ports whose SQL changed at the pin.

The chunk's trigger functions (guards, append-only trails, derived state) stay in SQL with the helpers they and
operators call. Their triggers are platform.schema.06's rows, so each case attaches the head trigger
(docs/port/schema/accounted_public_schema.sql) inside the test's transaction when the database does not have it yet,
as test_pg_schema_04_functions does. The four replaced functions are exercised on their existing triggers, on the
lines the pin changed. Guards gated on Supabase's client roles (stamp_sie_undone_at) pass Fortknox's single role, so
their refusals are strict xfail (DECISIONS 2026-11-30).
"""

from datetime import date
from uuid import UUID, uuid4

import pytest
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
    for period in (s.fiscal_period_id, closed):
      await run(
        session,
        "INSERT INTO fiscal_period_frameworks (company_id, fiscal_period_id, framework, source) VALUES (:c, :p, 'k3', 'annual_report')",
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
