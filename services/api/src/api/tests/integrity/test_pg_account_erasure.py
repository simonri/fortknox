"""Port of tests/pg/account-erasure.pg.test.ts (migration *_complete_account_erasure.sql).

Accounted never deleted auth.users: account deletion kept the row as a banned tombstone so BFL-retained bookkeeping
keeps its foreign keys. In Fortknox the tombstone is the `users` row (PLAN 4.1 step 2), every former FK to auth.users
points at it, and no `ON DELETE CASCADE` to it ever fires. Personal data is erased only where
public.erase_user_personal_data says so (kept in SQL, db_objects sql_integrity), which the account deletion entry
point api.common.account_erasure.anonymize_user_account (the port of the anonymize_user_account RPC) runs after its
guards.

The first test is the ratchet that stops a new user-keyed table slipping past erasure: every foreign key from public
to users must be classified here.

Translated: auth.users is public.users (email NULL, has_password false on the tombstone). Dropped under PLAN 4.1
step 4: 'erase_user_personal_data cannot be executed by anon, authenticated or service_role' (no such roles; the API
is the only database client and calls it only through anonymize_user_account), and the auth.identities,
auth.refresh_tokens and auth.sessions assertions of the behavioural case (sessions and identities live in Auth0,
whose user the auth module's deletion route deletes; see the comment in erase_user_personal_data).
"""

import json
import re
from uuid import UUID, uuid4

import pytest
from api.common.account_erasure import AccountErasureError, anonymize_user_account
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user, refused, scalar
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Removed, or revoked and shredded, by public.erase_user_personal_data.
ERASED = frozenset(
  {
    # Access and credentials
    "api_keys.user_id",
    "calendar_feeds.user_id",
    "company_members.user_id",
    "oauth_client_registrations.user_id",
    "oauth_flows.user_id",
    "provider_otc.user_id",
    "skatteverket_tokens.user_id",
    "team_members.user_id",
    # Identity
    "bankid_enrichment.user_id",
    "bankid_identities.user_id",
    "payment_signers.user_id",
    "profiles.id",
    "whatsapp_link_codes.user_id",
    "whatsapp_phone_links.user_id",
    # Personal settings and per-user operational state
    "agent_rate_counters.user_id",
    "email_change_requests.user_id",
    "idempotency_keys.user_id",
    "mcp_tasks.user_id",
    "notice_dismissals.user_id",
    "notification_log.user_id",
    "notification_settings.user_id",
    "push_subscriptions.user_id",
    "sandbox_seed_attempts.user_id",
    "company_formations.user_id",
    "user_preferences.user_id",
    # Conversations
    "agent_conversations.user_id",
    "chat_messages.user_id",
    "chat_sessions.user_id",
    # Consents given for a company: revoked in place, the rows stay
    "bank_connections.user_id",
    "mail_connections.connected_by",
  }
)

# Company-owned records that outlive the person: bookkeeping and its processing history under BFL 7 kap. 2 §, payroll
# and filings, company configuration and integrations. The column points at the tombstone id, which carries no
# personal data once erasure has run.
RETAINED = frozenset(
  {
    # Tables of the f55bc8614 re-pin (platform.schema.01), as tests/pg/account-erasure.pg.test.ts classifies them
    "account_reconciliation_settlements.settled_by",
    "account_reconciliation_settlements.undone_by",
    "agent_identities.paused_by",
    "agent_identities.sponsor_user_id",
    "agreements.created_by",
    "asset_components.user_id",
    "asset_value_adjustments.user_id",
    "autogiro_files.created_by",
    "bank_connect_invites.created_by",
    "bank_payment_allowance_requests.requested_by",
    "beneficial_owner_assessments.assessed_by",
    "booking_review_rules.created_by",
    "booking_review_rules.revoked_by",
    "booking_review_stamps.reviewed_by",
    "budgets.user_id",
    "byra_task_completions.done_by",
    "byra_task_rules.assignee_user_id",
    "byra_task_rules.created_by",
    "capital_changes.created_by",
    "cash_forecast_rows.created_by",
    "collection_case_events.actor_user_id",
    "collection_cases.opened_by",
    "collection_collected_payments.booked_by",
    "collection_connection_events.actor_user_id",
    "collection_connections.consented_by",
    "collection_connections.ended_by",
    "collection_connections.ladder_enabled_by",
    "collection_connections.terms_accepted_by",
    "collection_connections.user_id",
    "collection_payment_forwards.attention_resolved_by",
    "collection_settlement_lines.account_chosen_by",
    "collection_settlements.booked_by",
    "collection_settlements.duplicate_cleared_by",
    "collection_settlements.ignored_by",
    "collection_sweep_hits.resolved_by",
    "company_attest_limits.updated_by",
    "company_attest_limits.user_id",
    "company_attest_policies.updated_by",
    "company_attest_substitutes.created_by",
    "company_attest_substitutes.substitute_user_id",
    "company_attest_substitutes.user_id",
    "company_bank_payment_allowances.granted_by",
    "company_capability_config.decided_by",
    "company_grant_settings.decided_by",
    "company_grant_uses.reviewed_by",
    "company_grants.accepted_by",
    "company_grants.revoked_by",
    "company_group_links.user_id",
    "company_payment_verifications.started_by",
    "company_portals.created_by",
    "company_questions.answered_by",
    "company_questions.created_by_user_id",
    "company_roles.created_by",
    "company_signatory_rules.created_by",
    "contract_revenue_contracts.user_id",
    "contract_revenue_settings.user_id",
    "corporate_decisions.created_by",
    "corporate_meetings.created_by",
    "counterparty_setoffs.user_id",
    "deferred_tax_assessments.updated_by",
    "digital_mailbox_connections.receive_connected_by",
    "digital_mailbox_connections.send_activated_by",
    "digital_mailbox_dispatches.sent_by",
    "dividends.created_by",
    "finance_leases.user_id",
    "fiscal_period_frameworks.user_id",
    "forenklat_arsbokslut_inputs.eligibility_confirmed_by",
    "forenklat_arsbokslut_inputs.updated_by",
    "ink3_underlag_inputs.updated_by",
    # Bookkeeping, documents and their processing history
    "account_reconciliation_attachments.removed_by",
    "account_reconciliation_attachments.uploaded_by",
    "account_reconciliations.reopened_by",
    "account_reconciliations.signed_by",
    "accrual_schedule_installments.user_id",
    "accrual_schedules.user_id",
    "assets.user_id",
    "bank_file_imports.user_id",
    "bokslut_checklist_items.done_by",
    "bokslut_checklist_items.updated_by",
    "chart_of_accounts.user_id",
    "depreciation_schedules.user_id",
    "document_attachments.uploaded_by",
    "document_attachments.user_id",
    "document_classifications.decided_by_user_id",  # Who settled a document's type or relevance.
    "agents.user_id",  # The person behind a review of an Arkiv record.
    "document_links.created_by_user_id",  # Who tied a document to a party, agreement or asset.
    "company_facts.approved_by_user_id",  # Who approved an agent's fact proposal.
    "arkiv_findings.resolved_by_user_id",  # Who closed a lint finding.
    "event_log.user_id",
    "fiscal_period_tax_adjustments.user_id",
    "fiscal_periods.user_id",
    "journal_entries.user_id",
    "journal_entry_no_doc_required.user_id",
    "operations.user_id",
    "payment_match_log.user_id",
    "pending_operations.user_id",
    "receipts.user_id",
    "sie_account_mappings.user_id",
    "sie_imports.user_id",
    "sie_imports.execution_actor_id",
    "migration_jobs.user_id",  # Company import provenance and recovery.
    "register_import_runs.user_id",  # Who ran a customer/supplier/article import.
    "register_import_runs.undone_by",  # Who undid it.
    "invoice_completion_work.user_id",  # Company invoice recovery, no personal payloads.
    "bokio_supplier_completion_work.user_id",  # Company supplier recovery and attribution.
    "migration_source_records.user_id",  # Stable provider identities.
    "sie_import_chunks.user_id",  # Import provenance and resumable accounting work.
    "sie_duplicate_repair_items.user_id",  # Reviewed corrections and their immutable receipts.
    "skattekonto_file_imports.user_id",
    "transaction_voucher_links.user_id",
    "transactions.user_id",
    "voucher_gap_explanations.user_id",
    "voucher_sequences.user_id",
    # Invoicing, purchasing and sales channels
    "articles.user_id",
    "customers.user_id",
    "invoice_deliveries.user_id",
    "invoice_inbox_items.user_id",
    "invoice_payments.user_id",
    "invoice_reminders.user_id",
    "invoices.user_id",
    "peppol_access.requested_by",
    "peppol_deliveries.user_id",
    "peppol_registrations.user_id",
    "recurring_invoice_schedules.user_id",
    "rot_rut_payout_requests.user_id",
    "sales_orders.user_id",
    "supplier_invoice_payments.user_id",
    "supplier_invoices.user_id",
    "supplier_payment_batches.cancelled_by",
    "supplier_payment_batches.user_id",
    "suppliers.user_id",
    "webshop_orders.manually_booked_by",
    "webshop_orders.user_id",
    # Payroll, expenses and filings
    "agi_declarations.submitted_by",
    "agi_declarations.user_id",
    "employee_benefits.user_id",
    "employee_opening_balances.created_by",
    "employee_opening_balances.updated_by",
    "employee_recurring_lines.user_id",
    "employees.user_id",
    "expense_claims.user_id",
    "expense_payout_batches.user_id",
    "mileage_trips.user_id",
    "salary_payment_files.user_id",  # Archived bank payment files: BFL 7 kap. 1 §, seven-year retention.
    "salary_payslip_deliveries.user_id",
    "salary_payslip_links.user_id",
    "salary_runs.approved_by",
    "salary_runs.booked_by",
    "salary_runs.user_id",
    "shift_premium_rules.created_by",
    "tax_assessment_notices.user_id",
    "vacation_year_closures.closed_by",
    # Annual reports and Bolagsverket
    "annual_report_profiles.user_id",
    "annual_report_validation_runs.user_id",
    "annual_report_versions.finalized_by",
    "annual_report_versions.user_id",
    "arsredovisning_narratives.user_id",
    "arsredovisning_signature_requests.evidence_recorded_by",
    "arsredovisning_signature_requests.user_id",
    "arsredovisning_submissions.user_id",
    "bolagsverket_avtal_acceptances.user_id",
    "bolagsverket_subscriptions.user_id",
    # Company, team and configuration
    "agent_memory.created_by_user_id",
    "agent_profiles.verified_by_user_id",
    "company_skills.created_by",
    "community_feedback.user_id",  # An upvote on a shared item: one count among others, no personal content.
    "api_keys.sod_acknowledged_by",
    "booking_template_hidden.hidden_by",
    "booking_template_library.created_by",
    "brand_signup_allowlist.created_by",
    "categorization_templates.user_id",
    "companies.created_by",
    "company_invitations.invited_by",
    "company_members.invited_by",
    "company_settings.user_id",
    "counterparty_aliases.user_id",
    "deadlines.user_id",
    "extension_data.user_id",
    "mapping_rules.user_id",
    "parties.user_id",
    "party_decisions.user_id",
    "party_facts.user_id",
    "party_identities.user_id",
    "team_invitations.invited_by",
    "teams.created_by",
    # Company integrations: the company's accounts, not the person's
    "shopify_connections.user_id",
    "skatteverket_company_connections.created_by",
    "stripe_connections.user_id",
    "webshop_store_settings.user_id",
    "woocommerce_connections.user_id",
    "zettle_connections.user_id",
    # Tables of platform.schema.02, as tests/pg/account-erasure.pg.test.ts classifies them
    "inventory_counts.user_id",
    "invoice_write_offs.decided_by",
    "k10_owner_inputs.updated_by",
    "k3_transitions.created_by",
    "ku31_filings.famansforetag_confirmed_by",
    "ku31_filings.last_generated_by",
    "legal_acceptances.user_id",
    "migration_jobs.review_accepted_by",
    "ne_declaration_inputs.updated_by",
    "owner_loan_interest.updated_by",
    "owner_loans.created_by",
    "payment_order_batches.signer_user_id",
    "payment_order_batches.user_id",
    "payment_order_events.actor_user_id",
    "payment_orders.approved_by",
    "payment_orders.cancelled_by",
    "payment_orders.submitted_by",
    "payment_orders.user_id",
    "payment_signing_links.created_by",
    "pos_connections.created_by",
    "pos_connections.ended_by",
    "pos_sales_days.booked_by",
    "rattelse_actor_names.user_id",
    "securities_and_contingencies.user_id",
    "service_accounts.created_by",
    "service_accounts.revoked_by",
    "service_accounts.sponsor_user_id",
    "share_register_events.created_by",
    "share_register_settings.setup_completed_by",
    "shareholder_contributions.created_by",
    "signing_request_signers.user_id",
    "signing_requests.created_by",
    "suggestion_log.resolved_by",
    "supplier_invoice_attest_batches.attester_user_id",
    "supplier_invoice_attest_links.attester_user_id",
    "supplier_invoice_attestations.on_behalf_of",
    "supplier_invoice_attestations.user_id",
    "supplier_invoices.approved_by",
    "supplier_payee_confirmations.decided_by",
    "tax_loss_carryforwards.updated_by",
    "usage_consents.accepted_by",
    "usage_consents.revoked_by",
    "usage_requests.requested_by",
    "vat_check_reviews.actor",
    "vat_momsredovisning_marks.actor",
  }
)

# Erased tables the behavioural test seeds and expects to be emptied for the user.
DELETED_FOR_USER = (
  "agent_conversations",
  "agent_rate_counters",
  "bankid_enrichment",
  "bankid_identities",
  "calendar_feeds",
  "chat_messages",
  "chat_sessions",
  "company_members",
  "email_change_requests",
  "idempotency_keys",
  "mcp_tasks",
  "notice_dismissals",
  "notification_log",
  "notification_settings",
  "oauth_client_registrations",
  "oauth_flows",
  "push_subscriptions",
  "sandbox_seed_attempts",
  "skatteverket_tokens",
  "user_preferences",
)

_BANK_CONNECTION = """
  INSERT INTO bank_connections (user_id, company_id, provider, status, session_id, authorization_id, oauth_state, accounts_data)
  VALUES (:u, :c, 'seb-se', 'active', 'session-1', 'authorization-1', 'state-1', '[{"iban": "SE0000000000000000000000"}]'::jsonb)
  RETURNING id
"""

_BANK_STATE = "SELECT status, session_id, authorization_id, oauth_state, accounts_data FROM bank_connections WHERE id = :id"
_REVOKED = ("revoked", None, None, None, None)


async def _count_for_user(session: AsyncSession, table: str, user_id: UUID) -> int:
  return await scalar(session, f"SELECT count(*)::int FROM {table} WHERE user_id = :u", u=user_id)


class TestAccountErasure:
  async def test_classifies_every_foreign_key_from_public_to_users_as_erased_or_retained(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT c.relname || '.' || a.attname AS fk
          FROM pg_constraint con
          JOIN pg_class c ON c.oid = con.conrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public'
          JOIN LATERAL unnest(con.conkey) AS k(attnum) ON true
          JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
         WHERE con.contype = 'f' AND con.confrelid = 'public.users'::regclass
      """)
    )
    actual = set(rows.scalars())

    unclassified = sorted(fk for fk in actual if fk not in ERASED and fk not in RETAINED)
    stale = sorted(fk for fk in ERASED | RETAINED if fk not in actual)

    # A new foreign key to users: its ON DELETE CASCADE never fires (deleted accounts keep a tombstone users row), so
    # decide: erase it in public.erase_user_personal_data and add it to ERASED, or add it to RETAINED because the
    # company must keep it.
    assert unclassified == []
    # A classified foreign key no longer exists: remove it from the list.
    assert stale == []
    assert sorted(ERASED & RETAINED) == []

  async def test_erase_user_personal_data_reaches_every_table_classified_as_erased(self, session: AsyncSession) -> None:
    definition = await scalar(session, "SELECT pg_get_functiondef('public.erase_user_personal_data(uuid)'::regprocedure)")
    # Strip comments first, then require a real DELETE or UPDATE on the table: a mention in a comment or a join must
    # not count as erasing it.
    body = re.sub(r"--[^\n]*", "", definition)
    tables = dict.fromkeys(fk.split(".")[0] for fk in ERASED)
    missing = [table for table in tables if not re.search(rf"\b(DELETE\s+FROM|UPDATE)\s+public\.{table}\b", body, re.IGNORECASE)]
    assert missing == []

  async def test_erases_personal_data_revokes_consents_and_keeps_company_records(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    # The TS seeded auth.users.raw_user_meta_data before asserting it came back {}; its counterpart here is
    # users.has_password (server default false), so set it true first or the tombstone assertion proves nothing.
    await session.execute(text("UPDATE users SET has_password = true WHERE id = :u"), {"u": user_id})
    company_id = await insert_company(session, user_id, name="Erasure Test EF", entity_type="enskild_firma")
    await insert_company_member(session, company_id, user_id, "owner")
    fiscal_period_id = await insert_fiscal_period(session, user_id, company_id)
    # Owning only archived companies is what lets a user delete the account.
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})

    params = {"u": user_id, "c": company_id}
    await session.execute(
      text("""
        INSERT INTO profiles (id, email, full_name, avatar_url)
        VALUES (:u, :email, 'PG Erasure', 'https://example.test/a.png')
        ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email, full_name = EXCLUDED.full_name, avatar_url = EXCLUDED.avatar_url
      """),
      {"u": user_id, "email": f"pg-real-{user_id}@test.invalid"},
    )
    await session.execute(
      text("INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc) VALUES (:u, :hash, '\\x00'::bytea)"),
      {"u": user_id, "hash": str(uuid4())},
    )
    await session.execute(
      text("INSERT INTO bankid_enrichment (user_id, company_roles) VALUES (:u, CAST(:roles AS jsonb))"),
      {"u": user_id, "roles": json.dumps([{"companyRegistrationNumber": "1900010100000000", "legalEntityType": "Enskild näringsidkare"}])},
    )
    await session.execute(
      text("""
        INSERT INTO skatteverket_tokens (user_id, company_id, access_token, refresh_token, expires_at)
        VALUES (:u, :c, 'access', 'refresh', now() + interval '1 hour')
      """),
      params,
    )
    conversation_id = await scalar(
      session, "INSERT INTO agent_conversations (company_id, user_id, intent_id) VALUES (:c, :u, 'pg-erasure') RETURNING id", **params
    )
    await session.execute(
      text("""INSERT INTO agent_messages (conversation_id, role, content) VALUES (:id, 'user', '{"text": "hej"}'::jsonb)"""), {"id": conversation_id}
    )
    await session.execute(text("INSERT INTO agent_rate_counters (user_id, window_kind, window_key) VALUES (:u, 'day', '2026-09-10')"), params)
    chat_id = await scalar(session, "INSERT INTO chat_sessions (user_id, company_id) VALUES (:u, :c) RETURNING id", **params)
    await session.execute(
      text("INSERT INTO chat_messages (session_id, user_id, role, content, company_id) VALUES (:s, :u, 'user', 'hej', :c)"), {**params, "s": chat_id}
    )
    await session.execute(
      text("INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth) VALUES (:u, 'https://push.example.test/1', 'p256dh', 'auth')"), params
    )
    await session.execute(text("INSERT INTO notification_settings (user_id) VALUES (:u)"), params)
    await session.execute(
      text("INSERT INTO notification_log (user_id, notification_type, reference_id, days_before) VALUES (:u, 'tax_deadline', gen_random_uuid(), 7)"),
      params,
    )
    await session.execute(text("INSERT INTO notice_dismissals (company_id, user_id, notice_id) VALUES (:c, :u, 'pg-erasure')"), params)
    await session.execute(text("INSERT INTO email_change_requests (user_id, target_email) VALUES (:u, 'new@example.test')"), params)
    await session.execute(text("INSERT INTO calendar_feeds (user_id, company_id) VALUES (:u, :c)"), params)
    await session.execute(
      text("""
        INSERT INTO oauth_flows (id, kind, company_id, user_id, origin, redirect_uri, expires_at)
        VALUES (:id, 'skatteverket', :c, :u, 'https://app.example.test', 'https://app.example.test/cb', now() + interval '10 minutes')
      """),
      {**params, "id": str(uuid4())},
    )
    await session.execute(
      text("INSERT INTO oauth_client_registrations (user_id, client_name, redirect_uri) VALUES (:u, 'pg-erasure', 'https://client.example.test/cb')"),
      params,
    )
    await session.execute(
      text("INSERT INTO idempotency_keys (user_id, company_id, key, request_hash, response_status) VALUES (:u, :c, :key, 'hash', 'success')"),
      {**params, "key": str(uuid4())},
    )
    await session.execute(text("INSERT INTO mcp_tasks (company_id, user_id, tool_name) VALUES (:c, :u, 'pg_erasure')"), params)
    await session.execute(text("INSERT INTO sandbox_seed_attempts (user_id, status) VALUES (:u, 'complete')"), params)
    await session.execute(text("INSERT INTO user_preferences (user_id) VALUES (:u)"), params)
    bank_id = await scalar(session, _BANK_CONNECTION, **params)
    mail_id = await scalar(
      session,
      """
      INSERT INTO mail_connections (company_id, provider, email_address, encrypted_refresh_token, encrypted_access_token, connected_by, status)
      VALUES (:c, 'gmail', 'person@example.test', 'enc-refresh', 'enc-access', :u, 'active')
      RETURNING id
      """,
      **params,
    )

    for table in DELETED_FOR_USER:
      assert await _count_for_user(session, table, user_id) > 0, f"seeded {table}"

    await anonymize_user_account(session, user_id, caller_user_id=user_id)

    for table in DELETED_FOR_USER:
      assert await _count_for_user(session, table, user_id) == 0, f"{table} after erasure"

    assert await scalar(session, "SELECT count(*)::int FROM agent_messages WHERE conversation_id = :id", id=conversation_id) == 0

    assert tuple((await session.execute(text(_BANK_STATE), {"id": bank_id})).one()) == _REVOKED

    mail = (
      await session.execute(
        text("SELECT status, email_address, encrypted_refresh_token, encrypted_access_token, connected_by FROM mail_connections WHERE id = :id"),
        {"id": mail_id},
      )
    ).one()
    assert mail.status == "revoked"
    assert "person@example.test" not in mail.email_address
    assert mail.encrypted_refresh_token == ""
    assert mail.encrypted_access_token is None
    assert mail.connected_by is None

    profile = (
      await session.execute(text("SELECT email, full_name, avatar_url, anonymized_at IS NOT NULL AS anonymized FROM profiles WHERE id = :u"), params)
    ).one()
    assert tuple(profile) == (None, None, None, True)

    # auth.users' email and raw_user_meta_data: the users tombstone keeps no address and no password flag.
    account = (await session.execute(text("SELECT email, has_password FROM users WHERE id = :u"), params)).one()
    assert tuple(account) == (None, False)

    # Company records stay, pointing at the tombstone id.
    kept = (
      await session.execute(
        text("""
          SELECT (SELECT count(*)::int FROM companies WHERE id = :c AND created_by = :u),
                 (SELECT count(*)::int FROM fiscal_periods WHERE id = :fp)
        """),
        {**params, "fp": fiscal_period_id},
      )
    ).one()
    assert tuple(kept) == (1, 1)

    # The repair pass runs the same function over tombstones that were already anonymized: a second run must be a
    # clean no-op.
    await session.execute(text("SELECT erase_user_personal_data(:u)"), params)
    assert await scalar(session, "SELECT status FROM bank_connections WHERE id = :id", id=bank_id) == "revoked"

  async def test_erases_the_psu_ids_kept_for_the_persons_connections_and_signings_and_keeps_everyone_elses(self, session: AsyncSession) -> None:
    # bank_connection_psus and payment_batch_psus have no key to users: their rows go with their connection or signing
    # (ON DELETE CASCADE), and erasure deletes those of the connections the person owns and of the signings they
    # submitted or signed (the connections are revoked anyway).
    user_id = await insert_user(session)
    other_id = await insert_user(session)
    company_id = await insert_company(session, other_id, name="PSU Erasure AB")
    await insert_company_member(session, company_id, other_id, "owner")
    await insert_company_member(session, company_id, user_id, "member")

    async def connection(owner: UUID) -> UUID:
      connection_id = await scalar(
        session,
        "INSERT INTO bank_connections (user_id, company_id, provider, status, session_id) VALUES (:u, :c, 'seb-se', 'active', :s) RETURNING id",
        u=owner,
        c=company_id,
        s=str(uuid4()),
      )
      await session.execute(
        text("INSERT INTO bank_connection_psus (connection_id, company_id, psu_id_enc, source) VALUES (:id, :c, '\\xc0ffee'::bytea, 'typed')"),
        {"id": connection_id, "c": company_id},
      )
      return connection_id

    async def signing(submitted_by: UUID, signed_by: UUID | None) -> UUID:
      batch_id = await scalar(
        session,
        """INSERT INTO payment_order_batches (company_id, user_id, signer_user_id, provider, signing_target, order_count, total_amount, currency)
           VALUES (:c, :u, :s, 'open_payments', 'payment', 1, 1000, 'SEK') RETURNING id""",
        c=company_id,
        u=submitted_by,
        s=signed_by,
      )
      await session.execute(
        text("INSERT INTO payment_batch_psus (batch_id, company_id, psu_id_enc) VALUES (:id, :c, '\\xc0ffee'::bytea)"),
        {"id": batch_id, "c": company_id},
      )
      return batch_id

    own = await connection(user_id)
    others = await connection(other_id)
    submitted = await signing(user_id, None)
    signed = await signing(other_id, user_id)
    unrelated = await signing(other_id, other_id)

    await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": user_id})

    async def left(table: str, key: str, row_id: UUID) -> int:
      return await scalar(session, f"SELECT count(*)::int FROM {table} WHERE {key} = :id", id=row_id)

    assert await left("bank_connection_psus", "connection_id", own) == 0
    assert await left("bank_connection_psus", "connection_id", others) == 1
    assert await left("payment_batch_psus", "batch_id", submitted) == 0
    assert await left("payment_batch_psus", "batch_id", signed) == 0
    assert await left("payment_batch_psus", "batch_id", unrelated) == 1
    # The connection and the signings themselves stay: the company's records.
    assert await left("bank_connections", "id", own) == 1
    assert await left("payment_order_batches", "id", submitted) == 1

  async def test_revokes_a_bank_consent_in_a_migration_reset_source_company_and_keeps_the_archive_otherwise_immutable(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    source_company_id = await insert_company(session, user_id, name="Reset Source AB")
    replacement_company_id = await insert_company(session, user_id, name="Reset Replacement AB")
    await insert_company_member(session, source_company_id, user_id, "owner")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": source_company_id})

    # The connection goes in before the reset row: the archive refuses inserts too.
    bank_id = await scalar(session, _BANK_CONNECTION, u=user_id, c=source_company_id)
    await session.execute(
      text("""
        INSERT INTO company_migration_resets (source_company_id, replacement_company_id, reason, confirmation_snapshot, source_counts)
        VALUES (:s, :r, 'pg-real erasure test of a reset source', '{}'::jsonb, '{}'::jsonb)
      """),
      {"s": source_company_id, "r": replacement_company_id},
    )

    # A revoke that also changes anything else is still refused.
    async with refused(session, "(?i)immutable"):
      await session.execute(
        text("""
          UPDATE bank_connections
             SET status = 'revoked', session_id = NULL, authorization_id = NULL, oauth_state = NULL,
                 accounts_data = NULL, bank_name = 'changed'
           WHERE id = :id
        """),
        {"id": bank_id},
      )

    await anonymize_user_account(session, user_id, caller_user_id=user_id)

    assert tuple((await session.execute(text(_BANK_STATE), {"id": bank_id})).one()) == _REVOKED

    # Once only: the same revoke again would still bump updated_at on an immutable archive row, so it is refused, and
    # the repair pass (which only updates rows that still hold something) stays a no-op here.
    async with refused(session, "(?i)immutable"):
      await session.execute(
        text("""
          UPDATE bank_connections
             SET status = 'revoked', session_id = NULL, authorization_id = NULL, oauth_state = NULL, accounts_data = NULL
           WHERE id = :id
        """),
        {"id": bank_id},
      )
    await session.execute(text("SELECT erase_user_personal_data(:u)"), {"u": user_id})


class TestAnonymizeUserAccountGuards:
  """The RPC's guards, which the behavioural cases above pass through (Fortknox's own coverage of the port)."""

  async def test_refuses_another_users_account_an_active_owner_and_a_tombstone(self, session: AsyncSession) -> None:
    user_id = await insert_user(session)
    company_id = await insert_company(session, user_id)
    await insert_company_member(session, company_id, user_id, "owner")

    with pytest.raises(AccountErasureError, match="^Can only delete your own account$") as other:
      await anonymize_user_account(session, user_id, caller_user_id=uuid4())
    assert other.value.sqlstate == "P0001"

    with pytest.raises(AccountErasureError, match=r"^Cannot delete account: user still owns 1 active compan\(y/ies\)$") as owner:
      await anonymize_user_account(session, user_id, caller_user_id=user_id)
    assert owner.value.sqlstate == "P0001"

    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})
    await session.execute(text("INSERT INTO profiles (id) VALUES (:u) ON CONFLICT (id) DO NOTHING"), {"u": user_id})
    await anonymize_user_account(session, user_id, caller_user_id=user_id)
    with pytest.raises(AccountErasureError, match="^Account is already deleted$") as again:
      await anonymize_user_account(session, user_id, caller_user_id=user_id)
    assert again.value.sqlstate == "P0002"
