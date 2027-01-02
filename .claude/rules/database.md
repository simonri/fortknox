---
paths:
  - "services/api/migrations/**"
  - "services/api/src/api/models/**"
  - "services/api/src/api/tests/integrity/**"
---

# Database & Migrations

Use the `/db-migration` skill for new migrations (it replaces Accounted's `/supabase-migration`).

**Location**: `services/api/migrations/` (Alembic). `0001_baseline` holds Accounted's schema (`docs/port/schema/accounted_public_schema.sql`, the replay of its 1,088 Supabase migrations), `0002_reference_data` the seed; later changes are normal revisions. Kept SQL functions and triggers are alembic_utils entities under `services/api/src/api/models/sql/`.

## Migration Rules

1. Company-scoped tables: the model inherits `CompanyScoped` and declares `company_id`; repositories still filter by it explicitly. There is no RLS, no `anon`/`authenticated`/`service_role` role and no GRANT bookkeeping (PLAN §4.1 step 4).
2. Add the `updated_at` trigger via `update_updated_at_column()`.
3. UUID PKs: `DEFAULT uuid_generate_v4()`.
4. Company ownership: `company_id UUID REFERENCES companies NOT NULL` + `user_id UUID REFERENCES users NOT NULL`. Accounts are erased, not deleted: the `users` row stays as a tombstone, so classify every new FK to `users` for the account-erasure port of `erase_user_personal_data` (erase it, or retain it for the company).
5. Never modify an existing revision: create a new one.
6. Never modify the enforcement triggers (Accounted migration 017: immutability, balance, period lock, retention); they are legally required.
7. Apply locally with `uv run task db_migrate`; tests build their own databases with `alembic upgrade head`. Never `Base.metadata.create_all`.

**Integrity tests**: any change touching a trigger, a kept SQL function, a DEFERRABLE constraint or a `sanctioned()` flag must include or extend a test against real Postgres (Accounted's `*.pg.test.ts` are ported as pytest, e.g. `services/api/src/api/tests/integrity/`). Tests use Bessel's per-run database fixtures in `services/api/src/api/tests/conftest.py`.

## Key Tables (~170 live tables; the ones that matter)

- **Multi-tenant**: `companies`, `company_members`, `company_invitations`, `teams`, `team_members`, `team_invitations`, `user_preferences`, `profiles`, `users` (Fortknox's own, keyed by `auth0_sub`)
- **Bookkeeping**: `chart_of_accounts`, `fiscal_periods`, `journal_entries`, `journal_entry_lines`, `voucher_sequences`, `voucher_gap_explanations`, `journal_entry_rattelse_log` (immutable who/when log for inline rättelse)
- **Invoicing**: `customers`, `invoices`, `invoice_items`, `invoice_payments`, `invoice_inbox_items`
- **Suppliers**: `suppliers`, `supplier_invoices`, `supplier_invoice_items`, `supplier_payment_batches`, `supplier_payment_batch_items` (betalfil, pain.001)
- **Peppol**: `peppol_registrations`, `peppol_deliveries`, `peppol_delivery_events`, `peppol_delivery_evidence`, `peppol_inbound_documents`, `peppol_access`
- **Banking**: `bank_connections`, `transactions`, `bank_file_imports`, `payment_match_log`
- **Reconciliation**: `account_reconciliations`, `account_reconciliation_attachments`
- **Documents**: `document_attachments` (WORM), `receipts`, `receipt_line_items`
- **Settings**: `company_settings`, `mapping_rules`, `categorization_templates`, `booking_template_library`, `extension_data`
- **Dimensions**: `cost_centers`, `projects`
- **Tax/Deadlines**: `tax_rates`, `tax_table_rates`, `deadlines`, `calendar_feeds`, `skatteverket_tokens`
- **Skattekonto**: `skattekonto_transactions`, `skattekonto_file_imports`, `skattekonto_rules`, `tax_assessment_notices`
- **API/Auth**: `api_keys`, `bankid_identities` (`oauth_used_codes` is replaced by Auth0 DCR, PLAN §4.4)
- **Audit/Ops**: `audit_log` (immutable), `event_log` (30d TTL), `pending_operations`, `processing_history`, `ai_usage_tracking`, `automation_webhooks`, `company_migration_resets`
- **Inbox**: `invoice_inbox_items`, `company_inboxes`, `email_connections`
- **WhatsApp**: `whatsapp_phone_links`, `whatsapp_link_codes`, `whatsapp_conversations`, `whatsapp_messages`, `whatsapp_sender_rate_counters`
- **Webshop**: `webshop_orders` (Shopify/WooCommerce orders)
- **Salary**: `employees`, `salary_runs`, `salary_run_employees`, `salary_line_items`, `salary_payroll_config`, `agi_declarations`, `employee_vacation_balances`, `vacation_year_closures`
- **Annual report**: `annual_report_profiles`, `annual_report_versions`, `annual_report_validation_runs`
- **Providers**: `provider_consents`, `provider_consent_tokens`, `provider_otc`
- **Agent**: `agent_atom_registry` (inlined skill bodies, see below), `mcp_tasks`

## Key RPC Functions (now Python services)

Accounted's RPCs with `python_service` disposition in `docs/port/manifest/db_objects.csv` are ported into the owning module's service and dropped from SQL; the `SET LOCAL` flags they set are applied with `api.common.db.sanctioned()`.

- `create_company_with_owner()`: atomic company + owner creation
- `commit_journal_entry()`: atomic draft to posted with voucher number (`commit_entry` in `api.bookkeeping.engine`)
- `correct_entry_metadata()`, `correct_entry_lines_inline()`: inline rättelse (BFL 5 kap. 5 §) inside the same voucher; refused in locked/closed periods, logged to `journal_entry_rattelse_log`
- `next_voucher_number()`: concurrent-safe voucher generation
- `detect_voucher_gaps()`: BFNAR 2013:2 gap detection
- `generate_invoice_number()`, `get_next_arrival_number()`, `generate_delivery_note_number()`: sequence generators
- `seed_chart_of_accounts()`: BAS chart seeding per entity type
- `validate_and_increment_api_key()`: atomic rate limiting (Redis plus a DB update, PLAN §4.4)
- `claim_due_webhook_deliveries()`: concurrent-safe claim of due `automation_webhooks` deliveries for the webhook cron
- `create_supplier_payment_batch()`: atomic betalfil batch creation (locks invoices, rechecks active batches in-transaction, header + items together)
- `get_unlinked_1930_lines()`: bank reconciliation helper
- `cleanup_sandbox_user()`, `cleanup_expired_sandbox_users()`: sandbox lifecycle
- `user_company_ids()`, `current_active_company_id()`: Accounted's RLS helpers, dropped; tenancy resolves the active company from `user_preferences.active_company_id` in `RequestContext` (PLAN §4.2)

## Key Triggers (kept in SQL)

- `check_journal_entry_balance()`: debit must equal credit
- `enforce_journal_entry_immutability()`: posted entries cannot be modified
- `enforce_period_lock()`: no entries in closed/locked periods
- `enforce_company_lock_date()`: company-wide bookkeeping lock date
- `block_document_deletion()`: WORM compliance
- `enforce_retention_journal_entries()`: 7-year retention
- `audit_log_immutable()`: audit log cannot be modified
- `write_audit_log()`: auto-audit on DML operations
- `sync_team_member_to_companies()`: auto-sync team to company membership

## Agent skill bodies (`agent_atom_registry`)

Skill content is authored in `.claude/skills/**/SKILL.md` and inlined into the DB `body` column (not read from disk at runtime). Only the curated tiers become atoms: `swedish-*` (horizontal), `industry/<slug>` (vertical), `modifier/<slug>` (modifier); other Claude Code skills never become atoms. The MCP server exposes only atoms with `mcp_exposed = true`. After editing an atom SKILL.md, run `uv run python -m api.cli agent generate-skill-bodies` (from `services/api`) and commit the Alembic revision and manifest it writes; `--check` (run by `scripts/check.sh` and the tests) fails until you do.
