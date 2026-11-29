# Accounted schema snapshot

Generated on 2026-11-29 from `erp-mafia/accounted@f55bc8614` (the head of [../PIN](../PIN)). All 1,716 files in
`supabase/migrations/` were replayed, in filename order with `ON_ERROR_STOP`, onto `supabase/postgres:15.8.1.060`,
after `tests/pg/bootstrap.sql` and `supabase/bootstrap.sql`. The replay had zero failures.

| File | Content |
|---|---|
| `accounted_public_schema.sql` | `pg_dump --schema-only --no-owner --no-privileges -n public`: 365 tables, every function, trigger, index, constraint and policy |
| `accounted_seed_data.sql` | `pg_dump --data-only` of the tables the migrations seed: agent_atom_registry (154), processing_event_types (64), booking_template_library (26), skattekonto_rules (11), currencies (8), ai_model_prices (3), salary_payroll_config (1), collection_sync_state (1) |
| `tables.psv` | table, column count, seeded rows, md5 of its definition (columns with type, nullability, generation and default; constraints; indexes), md5 of its seeded rows without volatile columns |
| `functions.psv` | name, language, security definer, is trigger fn, triggers using it, references auth.*, source length, md5 of `pg_get_functiondef` (one line per overload) |
| `triggers.psv` | table, trigger, function, md5 of `pg_get_triggerdef` |
| `policies.psv` | table, policy, command, USING + WITH CHECK, md5 of permissive, roles, command, USING and WITH CHECK |
| `pg_cron.psv` | the three pg_cron jobs |
| `rpc_calls.txt` | `.rpc('<name>')` call counts from Accounted's TS (functions with disposition `python_service`) |
| `base/` | the same catalogs (no SQL) of the previous pin, `b0b481b9d`: 1,088 migrations, 229 tables. `inventory.py --repin` compares the hashes to find changed objects. |

`agent_telemetry_rollup_days` also holds rows after the replay, but they are a backfill relative to the replay date
(its last 180 days), not reference data, so the seed leaves them out.

Required Postgres extensions: `uuid-ossp`, `pgcrypto`, `btree_gist`, `pg_trgm`, `vector`. The schema does not use
vault, pg_net or Supabase storage functions.

The integrity triggers pass permission between RPCs and triggers through GUCs. They read
`request.jwt.claims` for the actor and `gnubok.allow_*`, `gnubok.sandbox_cleanup`, `app.sie_repair_job` and
`accounted.peppol_projection_update` flags. PLAN.md section 4.1 describes how Fortknox keeps that contract.

Fortknox's baseline (revisions 0001-0003, `tools/build_baseline.py`) was built from the `b0b481b9d` snapshot and is
frozen. What changed since then reaches Fortknox through the `platform.schema.NN` chunks (new Alembic revisions), so
`tools/schema_diff.sh` reports those differences until the schema chunks have landed.

## Rebuilding the snapshot (and the replay DB parity tests need)

```bash
docs/port/tools/schema_snapshot.sh ~/.cache/fortknox/accounted-f55bc8614 /tmp/accounted-schema 55449
cp /tmp/accounted-schema/{accounted_public_schema.sql,accounted_seed_data.sql,*.psv,rpc_calls.txt} docs/port/schema/
```

The script starts its own `supabase/postgres:15.8.1.060` container on the given port (never the fortknox compose
stack or `api-db-1`), replays the bootstrap files and every migration in filename order with `ON_ERROR_STOP`, lists
any failing file in `replay_failures.txt` and dumps the files above. `KEEP=1` leaves the container running, for
DB-level parity against Accounted's own RPCs (`postgresql://postgres:postgres@127.0.0.1:55449/postgres`).
