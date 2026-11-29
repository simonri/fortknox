export const meta = {
  name: "fortknox-wave0-foundation",
  description:
    "Wave 0 of the Accounted -> Fortknox port: strip Bessel and set up infra, DB baseline in four steps, parity harness, then the foundation modules in dependency order",
  whenToUse:
    "First workflow of the port; run from /home/simon/dev/fortknox on an up-to-date master",
  phases: [
    { title: "Strip", detail: "PLAN 7.3 task 0.1: remove Bessel domains/apps, rename, own dev stack, CI fit for the new repo" },
    { title: "Baseline", detail: "PLAN 7.3 task 0.3 as 0.3a SQL + gate, 0.3b models, 0.3c dispositions, 0.3d trigger tests" },
    { title: "Parity", detail: "PLAN 7.3 task 0.8 (harness part): Node parity runner against Accounted" },
    { title: "Foundation modules", detail: "dev_knowledge+platform, then auth+tenancy+events, then web_shell+integrations_core" },
  ],
};

const REPO = "/home/simon/dev/fortknox";
// The pinned Accounted tree: keep in step with docs/port/PIN (head). Never accounted-src (RULINGS ruling 15).
const ACC = "/home/simon/.cache/fortknox/accounted-f55bc8614";
const PORT_WAVE = `${REPO}/docs/port/workflows/port_wave.js`;

const TASK_RESULT = {
  type: "object",
  properties: {
    done: { type: "boolean" },
    merged: { type: "boolean" },
    pr: { type: "string" },
    remaining: { type: "number" },
    summary: { type: "string" },
    problems: { type: "array", items: { type: "string" } },
  },
  required: ["done", "merged", "pr", "remaining", "summary", "problems"],
};
const VERDICT = {
  type: "object",
  properties: { ok: { type: "boolean" }, problems: { type: "array", items: { type: "string" } } },
  required: ["ok", "problems"],
};
const WAVE_ARGS = {
  type: "object",
  properties: {
    wave: { type: "number" },
    modules: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "string" },
          chunks: {
            type: "array",
            items: {
              type: "object",
              properties: { id: { type: "string" }, layer: { type: "string" }, files: { type: "number" }, lines: { type: "number" } },
              required: ["id", "layer", "files", "lines"],
            },
          },
        },
        required: ["id", "chunks"],
      },
    },
  },
  required: ["wave", "modules"],
};

const branchSetup = (branch) =>
  `You are in a fresh worktree of ${REPO}. Run \`git fetch origin\`; if \`origin/${branch}\` exists \`git checkout --detach origin/${branch}\`, else \`git checkout --detach origin/master\`. Push with \`git push origin HEAD:${branch}\` (never master, never force). Run \`scripts/worktree-setup.sh\` once the checkout is in place. The Accounted source is ${ACC} (read-only).`;

const landSetup = (branch) =>
  `You are in a fresh worktree of ${REPO}. Run \`git fetch origin\` and \`git checkout -B ${branch} origin/${branch}\` (scripts/land.sh needs a named branch), then scripts/worktree-setup.sh. Merge origin/master in, push, and run scripts/land.sh to open the PR, wait for CI and merge it (you are authorized: docs/port/PLAN.md 7.1). Run scripts/land.sh in the foreground with the longest Bash timeout (600000 ms); it is idempotent, so if a call times out just run it again. Do not return until \`/usr/bin/gh pr view --json state\` says MERGED (or you have a concrete failure you could not fix); never return while land.sh is still running. Fix CI failures on the branch and rerun. After it merged run \`scripts/worktree-prune.sh --remove\`.`;

const DB_SOURCES =
  "Sources: docs/port/schema/accounted_public_schema.sql, accounted_seed_data.sql, functions.psv, triggers.psv, policies.psv, tables.psv and docs/port/manifest/db_objects.csv. Write manifest statuses to docs/port/manifest/status/platform.csv (table,key,status,notes) and run python3 docs/port/tools/inventory.py afterwards.";

// land: false keeps the work on the branch for the next task; repeat: N reruns the task until remaining == 0.
const TASKS = [
  {
    phase: "Strip",
    branch: "port/strip",
    title: "0.1 strip and rename",
    land: true,
    prompt: `Do task 0.1 of docs/port/PLAN.md section 7.3 using sections 3.1 and 3.2.
- Remove every Bessel domain module (API packages, models, tests, MCP tools, web routes and components that belong to them), apps/desktop, apps/ios, apps/landing, services/monitor, packages/axi, the iOS/desktop/landing CI workflows, the Swift client generation, and all Bessel Alembic revisions (start an empty history; task 0.3 adds the baseline).
- Rename bessel -> fortknox everywhere (package names @fortknox/*, env prefix FORTKNOX_, compose service and image names, CI, settings, docs, hooks; the main checkout path in CLAUDE.md and hooks is ${REPO}, not metron). Rewrite README.md and CLAUDE.md for Fortknox (keep Bessel's "How work flows" section, adapted). Copy LICENSE and NOTICE from ${ACC} and make the project AGPL-3.0-or-later.
- Own local dev stack: services/api/compose.yml becomes compose project "fortknox" with pgvector/pgvector:pg16 on 127.0.0.1:5442, redis --databases 128 on 6389, MinIO on 9010/9011, Mailpit on 1035 (SMTP) and 8035 (UI). It must not reuse or touch the existing api-db-1/api-redis-1 containers (they belong to the user's Bessel checkout at /home/simon/dev/metron). Start it with docker compose up -d.
- Env files: write fresh, credential-free services/api/.env, services/api/.env.testing and apps/web/.env with FORTKNOX_ variables pointing at that stack and FORTKNOX_AUTH_MODE=dev, both in your worktree and in the main checkout ${REPO} (you are explicitly allowed to write these gitignored files there; never copy Bessel's values or keys). Commit .env.example files documenting every variable.
- CI fit for the new repo: make .github/workflows/deploy.yml workflow_dispatch-only until switch-on (PLAN section 9), and make scripts/land.sh skip the deploy wait when deploy.yml has no push trigger. CI must not need secrets. Reset the client-compat baseline: this change removes every Bessel endpoint on purpose, so add a "Breaking-API: Bessel endpoints removed for the Fortknox port" trailer to the commit and make scripts/check_api_compat.sh pass on the next change.
- scripts/worktree-prune.sh --remove must also remove detached worktrees whose HEAD is contained in origin/master or in a remote branch and that have no uncommitted changes (the port's agents work detached).
- Done when the API boots with zero domain modules (health, auth with dev mode, users skeleton, MCP framework with no tools), the web app builds with an empty authenticated shell, scripts/check.sh --full and the remaining tests pass against the new stack, and make clients works.`,
  },
  {
    phase: "Baseline",
    branch: "port/db-baseline",
    title: "0.3a baseline SQL and gate",
    land: false,
    prompt: `Do part (a) of task 0.3 in docs/port/PLAN.md section 7.3, following section 4.1 steps 1-6, 8 and 9. ${DB_SOURCES}
Deliverables: users table and repointed FKs; schema app with current_user_id/current_company_id/actor_type/actor_label; Alembic revision 0001_baseline holding all tables, constraints, indexes, enums and the SQL functions and triggers with disposition sql_integrity or sql_keep (as alembic_utils entities), with every auth.*, request.jwt.claims and gnubok.actor_* reference rewritten to app.*; revision 0002_reference_data loading accounted_seed_data.sql; api.common.db.sanctioned() for SET LOCAL flags and the after_begin hook setting app.* from the request context; docs/port/tools/schema_diff.sh implementing the gate of 4.1 step 9 with an allowlist of the documented removals. Functions with disposition python_or_sql_review are not decided here: keep any that kept triggers call so the baseline works, and list them in your summary. Done when alembic upgrade head works on an empty database of the fortknox dev stack and schema_diff.sh is clean.`,
  },
  {
    phase: "Baseline",
    branch: "port/db-baseline",
    title: "0.3b models",
    land: false,
    repeat: 6,
    prompt: `Do part (b) of task 0.3 in docs/port/PLAN.md: curated SQLAlchemy models in services/api/src/api/models/ (one file per module group, Decimal for numeric, str account numbers, StrEnum for enums and CHECK value sets, relationships where FKs exist, CompanyScoped mixin for tables with company_id as defined in PLAN 4.2). ${DB_SOURCES}
Work in batches: look at which tables (db_objects.csv rows of type table) have no model yet, and model the next batch of about 40 tables, grouped by their module column. Add a test that every table in the migrated DB has exactly one model and that each model's columns match the DB (name, type, nullability). Mark modeled tables done in the status overlay. Return remaining = the number of tables still without a model after your batch.`,
  },
  {
    phase: "Baseline",
    branch: "port/db-baseline",
    title: "0.3c function dispositions",
    land: false,
    repeat: 10,
    prompt: `Do part (c) of task 0.3 in docs/port/PLAN.md: decide the disposition of db_objects.csv function rows with disposition python_or_sql_review, about 50 per run, using the rule in PLAN 4.1 step 5 (read each function body in accounted_public_schema.sql and grep the TS in ${ACC} for callers). ${DB_SOURCES}
For each decided function write a status row with notes "disposition=<sql_integrity|sql_keep|python_service|python_event_handler|drop> <one-line reason>". Functions that stay SQL and are not yet in the baseline get added through a new Alembic revision (alembic_utils), with auth references rewritten to app.*. Functions that move to Python stay todo for their module (the module's executor ports them). Return remaining = the number of python_or_sql_review functions still undecided.`,
  },
  {
    phase: "Baseline",
    branch: "port/db-baseline",
    title: "0.3d integrity trigger tests",
    land: true,
    prompt: `Do part (d) of task 0.3 in docs/port/PLAN.md: port the pg-real tests (${ACC}/tests/pg/*.pg.test.ts and their .sql fixtures) that exercise triggers and constraints that stay in SQL as pytest tests against the migrated DB: journal immutability and the sanctioned gnubok.allow_* paths, period lock, company lock date, balance on post (deferred constraint triggers), voucher number uniqueness, 7-year retention, document deletion block, audit log immutability and write_audit_log actor attribution through app.*, team-to-company membership sync. Mark the ported test files done in the status overlay with cases n/m. Also make \`alembic check\` clean after \`upgrade head\`: fix the model drift left by 0.3b/0.3c (FKs whose ondelete is SET NULL (col), idx_salary_absence_days_franvaro_specnum, the users table comment, and anything else it reports). Done when those tests pass, alembic check is clean, schema_diff.sh is still clean and scripts/check.sh --full is green.`,
  },
  {
    phase: "Parity",
    branch: "port/parity-harness",
    title: "0.8 parity harness",
    land: true,
    prompt: `Build the parity harness of docs/port/PLAN.md section 6 point 2. Create docs/port/tools/parity/: a setup script that rsyncs ${ACC} (without .env files) to $XDG_CACHE_HOME/fortknox/accounted-parity and runs npm ci there, and a runner run.mjs that, given an Accounted module path, export name and a fixture JSON ({cases:[{args:[...]}]}), runs the TS function with tsx for each case and writes {cases:[{args, result}]} (Dates and decimals serialized deterministically). Add services/api/src/api/tests/parity/conftest.py with a loader and a Decimal-aware exact compare helper. Prove it end to end with src/lib/bookkeeping/ore-rounding.ts and the Math.round(x*100)/100 idiom: record 100k random plus edge values (negatives, .005 boundaries, large amounts) and add api.money.js_round2 plus the ore-rounding port, passing against them. Document usage in docs/port/tools/parity/README.md.`,
  },
];

async function verifyAndFix(t, res) {
  for (let round = 0; round < 3; round++) {
    const v = await agent(
      `Adversarially verify Fortknox port task "${t.title}" on branch ${t.branch}. The task was:\n\n${t.prompt}\n\nThe executor reports: ${JSON.stringify(res)}\n\n${branchSetup(t.branch)} You are read-only: do not push. Check every deliverable named in the task yourself (open the files, run the commands and tests it names, scripts/check.sh --full). For batch tasks check only this batch plus the claimed remaining count. Return ok=true only if every deliverable exists and every check passes; otherwise list concrete problems.`,
      { label: `verify ${t.title}${round ? ` r${round}` : ""}`, phase: t.phase, schema: VERDICT, isolation: "worktree" },
    );
    if (v?.ok) return { ...res, verified: true };
    if (round === 2) return { ...res, done: false, verified: false, problems: v ? v.problems : ["verifier died"] };
    res =
      (await agent(
        `Fix Fortknox port task "${t.title}" on branch ${t.branch}. Task:\n\n${t.prompt}\n\nA verifier found:\n- ${(v ? v.problems : ["verifier died; re-run all checks"]).join("\n- ")}\n\n${branchSetup(t.branch)} Fix everything, commit, push. Return the structured result with merged=false.`,
        { label: `fix ${t.title} r${round + 1}`, phase: t.phase, schema: TASK_RESULT, isolation: "worktree" },
      )) || res;
  }
  return res;
}

async function runTask(t) {
  const runs = t.repeat || 1;
  let res = null;
  for (let i = 0; i < runs; i++) {
    res = await agent(
      `${t.prompt}\n\n${branchSetup(t.branch)}\nCommit and push as you go. Do not land. Return the structured result with merged=false.`,
      { label: `${t.title}${runs > 1 ? ` #${i + 1}` : ""}`, phase: t.phase, schema: TASK_RESULT, isolation: "worktree" },
    );
    if (!res) return { done: false, merged: false, problems: ["executor died"] };
    res = await verifyAndFix(t, res);
    // The verifier decides; executors sometimes report done=false for non-blocking follow-ups.
    if (res.verified === false) return res;
    if (t.repeat && res.remaining === 0) break;
    if (t.repeat && i === runs - 1 && res.remaining > 0) {
      return { ...res, done: false, problems: [`${res.remaining} items left after ${runs} batches`] };
    }
  }
  if (!t.land) return { ...res, done: true };
  const landed = await agent(`${landSetup(t.branch)} Return the structured result (done=true, merged, pr, remaining=0).`, {
    label: `land ${t.title}`,
    phase: t.phase,
    schema: TASK_RESULT,
    isolation: "worktree",
  });
  return landed || { ...res, merged: false, problems: ["land agent died"] };
}

const results = [];
for (const t of TASKS) {
  phase(t.phase);
  const r = await runTask(t);
  results.push({ task: t.title, ...r });
  if (!r.done || (t.land && !r.merged)) {
    log(`${t.title} did not complete; stopping wave 0 here so later tasks do not build on it.`);
    return { results, stopped_at: t.title };
  }
}

phase("Foundation modules");
const GROUPS = [
  ["dev_knowledge", "platform"],
  ["auth", "tenancy", "events"],
  ["web_shell", "integrations_core"],
];
for (const group of GROUPS) {
  const waveArgs = await agent(
    `In the main checkout ${REPO} (the session's own checkout; you may fast-forward it) run \`git pull --ff-only origin master\`, then \`python3 docs/port/tools/wave_args.py 0 --accounted ${ACC} ${group.map((m) => `--module ${m}`).join(" ")}\`. Return its JSON output exactly, as structured data.`,
    { label: `args ${group.join("+")}`, phase: "Foundation modules", schema: WAVE_ARGS, effort: "low" },
  );
  if (!waveArgs) return { results, stopped_at: group.join("+") };
  const r = await workflow({ scriptPath: PORT_WAVE }, waveArgs);
  results.push({ group, result: r });
  const notLanded = (r?.modules || []).filter((m) => !m.land?.merged).map((m) => m.id);
  if (notLanded.length) {
    log(`Not landed: ${notLanded.join(", ")}. Stopping wave 0; fix and resume.`);
    return { results, stopped_at: group.join("+"), not_landed: notLanded };
  }
}
return { results, done: true };
