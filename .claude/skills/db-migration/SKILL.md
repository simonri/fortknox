---
name: db-migration
description: "Write Alembic migrations for Fortknox with the tenancy, trigger and Swedish accounting constraints the schema relies on. Use when creating new tables, adding columns, modifying constraints (e.g. the journal_entries source_type CHECK), changing a kept SQL function or trigger, or any other DDL. Ensures legal compliance with BFL 7-year retention, immutability triggers and period lock enforcement."
---

# Fortknox Migrations

Adapted from Accounted's `supabase-migration` skill. Fortknox has no Supabase: no RLS policies, no
`anon`/`authenticated`/`service_role` roles, no GRANT bookkeeping, no PostgREST (docs/port/PLAN.md section 4.1).
Alembic owns the schema; never use `Base.metadata.create_all`.

## Revisions

- Generate with `uv run alembic revision --autogenerate -m "<description>"` (from `services/api`), then read and
  curate the output. Apply with `uv run task db_migrate`.
- `0001_baseline`, `0002_reference_data` and `0003_reviewed_functions` hold the Accounted schema, the seed and
  the reviewed SQL functions. Never edit an existing revision; add a new one.
- master has at most one head. If master gained a migration since you branched, point yours at master's head
  (`down_revision`) instead of adding a merge revision.
- Don't run a branch's migrations against the shared dev database. Tests build their own databases with
  `alembic upgrade head`.

## New company-scoped table

Tenancy lives in the app (PLAN section 4.2), not in the database. Every company-scoped table needs all of these;
missing any is a bug.

1. **Model** in `services/api/src/api/models/<group>.py`, inheriting `CompanyScoped` from `api.models.base`.
   The mixin declares no column: declare `company_id` yourself (`uuid`, FK to `companies.id`, nullability and
   `ON DELETE` chosen for the table). The ORM hook then filters every SELECT, UPDATE and DELETE on it.
2. **User references** point to `users.id` (there is no `auth.users`).
3. **Types:** `uuid` primary key, `Decimal`/`numeric` for money, text for account numbers, PG enums and CHECKs
   mirrored as `StrEnum`.
4. **Indexes:** at least `company_id` and every FK/filter column.
5. **updated_at trigger** running `public.update_updated_at_column()` (existing tables name it
   `<table>_updated_at`).
6. **Audit trigger** `audit_<table>` running `public.write_audit_log()` AFTER INSERT OR UPDATE OR DELETE.
7. **Repository filters** still filter on `company_id` explicitly (defense in depth), and the generic
   cross-tenant test (PLAN section 4.2) must cover the table's routes.

Cross-company access goes through `async with unscoped(reason=...)` (PLAN section 4.2), only from files on the
`scripts/check.sh` allowlist.

## Kept SQL functions and triggers

Functions and triggers that stay in SQL are alembic_utils entities, one file per function in
`services/api/src/api/models/sql/functions/<schema>.<name>.sql` and one file per table for its triggers in
`services/api/src/api/models/sql/triggers/<table>.sql`. `migrations/env.py` registers them, so changing one
is: edit the file, run autogenerate, check that the revision contains a `replace_entity` for it.

Rewrites of Accounted SQL read the actor from the `app` session context (`app.current_user_id()`,
`app.current_company_id()`, `app.actor_type()`, `app.actor_label()`), never `auth.uid()` or JWT claims.
Permission flags (`gnubok.allow_*` and the others listed in PLAN section 4.1 step 3) keep their names and are set
only by the Python service that replaces the RPC that used them, through `api.common.db.sanctioned()`.

## Expanding the source_type CHECK

When adding a new journal entry source type, redefine the constraint with the current list plus the new value.
Copy the list from the newest revision that redefines `journal_entries_source_type_check` (or from
`migrations/baseline/0001_baseline.sql` if none has); never retype it from memory, because a list missing an
existing value fails validation against posted rows. Mirror the new value in the model's `StrEnum`.

```sql
ALTER TABLE public.journal_entries
  DROP CONSTRAINT IF EXISTS journal_entries_source_type_check;
ALTER TABLE public.journal_entries
  ADD CONSTRAINT journal_entries_source_type_check
  CHECK (source_type IN (
    -- every value from the newest redefinition, then:
    'NEW_TYPE_HERE'
  )) NOT VALID;
ALTER TABLE public.journal_entries
  VALIDATE CONSTRAINT journal_entries_source_type_check;
```

## Protected triggers: never modify

These enforce legal requirements (BFL immutability, period lock, 7-year retention). They live in
`services/api/src/api/models/sql/triggers/` and are covered by
`services/api/src/api/tests/integrity/`:

- `enforce_journal_entry_immutability` (journal_entries): blocks edits/deletes on posted/reversed entries
- `enforce_journal_entry_line_immutability` (journal_entry_lines): blocks line changes on committed entries
- `enforce_period_lock` (journal_entries): blocks writes to closed/locked periods
- `block_document_deletion` (document_attachments): prevents deletion of documents linked to committed entries
- `enforce_retention_journal_entries` (journal_entries): 7-year retention
- `set_committed_at` (journal_entries) / `calculate_retention_expiry` (fiscal_periods): auto-set timestamps
- `check_balance_on_post` / `check_balance_on_posted_insert`: deferred balance constraint triggers

Never disable or bypass them, and never set a `gnubok.allow_*` flag outside the service that owns it.

## Common mistakes

1. Model with a `company_id` column that does not inherit `CompanyScoped`: reads leak across companies
2. Missing `updated_at` trigger: the column never updates
3. Missing audit trigger: no audit trail
4. Hardcoded UUIDs in data migrations: use subqueries
5. Forgetting the `source_type` CHECK expansion for a new entry generator
6. Editing a kept function in the database or an old revision instead of its entity file
7. A second Alembic head after rebasing on master
