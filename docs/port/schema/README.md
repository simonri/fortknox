# Accounted schema snapshot

Generated on 2026-11-15 from `erp-mafia/accounted@b0b481b9d`. All 1,088 files in `supabase/migrations/`
were replayed, in filename order with `ON_ERROR_STOP`, onto `supabase/postgres:15.8.1.060`, after
`tests/pg/bootstrap.sql` and `supabase/bootstrap.sql`. The replay had zero failures.

| File | Content |
|---|---|
| `accounted_public_schema.sql` | `pg_dump --schema-only --no-owner --no-privileges -n public`: 229 tables, every function, trigger, index, constraint and policy |
| `accounted_seed_data.sql` | `pg_dump --data-only` of the tables the migrations seed: agent_atom_registry (142), processing_event_types (59), booking_template_library (26), skattekonto_rules (9), currencies (7), ai_model_prices (3), salary_payroll_config (1) |
| `tables.psv` | table, column count, seeded rows |
| `functions.psv` | name, language, security definer, is trigger fn, triggers using it, references auth.*, source length |
| `triggers.psv` | table, trigger, function |
| `policies.psv` | table, policy, command, USING + WITH CHECK |
| `pg_cron.psv` | the two pg_cron jobs |
| `rpc_calls.txt` | `.rpc('<name>')` call counts from Accounted's TS (functions with disposition `python_service`) |

Required Postgres extensions: `uuid-ossp`, `pgcrypto`, `btree_gist`, `pg_trgm`, `vector`. The schema does not use
vault, pg_net or Supabase storage functions.

The integrity triggers pass permission between RPCs and triggers through GUCs. They read
`request.jwt.claims` for the actor and `gnubok.allow_*`, `gnubok.sandbox_cleanup`, `app.sie_repair_job` and
`accounted.peppol_projection_update` flags. PLAN.md section 4.1 describes how Fortknox keeps that contract.

## Rebuilding the replay DB (parity tests need it)

```bash
docker run -d --name fk-schema -e POSTGRES_PASSWORD=postgres -p 55439:5432 supabase/postgres:15.8.1.060
U=postgresql://postgres:postgres@127.0.0.1:55439/postgres
psql "$U" -v ON_ERROR_STOP=1 -q -f /home/simon/dev/accounted/tests/pg/bootstrap.sql
psql "$U" -v ON_ERROR_STOP=1 -q -f /home/simon/dev/accounted/supabase/bootstrap.sql
for f in /home/simon/dev/accounted/supabase/migrations/*.sql; do psql "$U" -v ON_ERROR_STOP=1 -q -f "$f" >/dev/null; done
```
