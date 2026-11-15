export const meta = {
  name: "fortknox-wave0-foundation",
  description:
    "Wave 0 of the Accounted -> Fortknox port: strip Bessel, DB baseline, parity harness, then the foundation modules in dependency order",
  whenToUse:
    "First workflow of the port; run from /home/simon/dev/fortknox on an up-to-date master",
  phases: [
    {
      title: "Strip",
      detail:
        "PLAN 7.3 task 0.1: remove Bessel domains/apps, rename to fortknox",
    },
    {
      title: "Baseline",
      detail:
        "PLAN 7.3 task 0.3: Postgres baseline, app.* shim, models, seed, schema gate",
    },
    {
      title: "Parity",
      detail:
        "PLAN 7.3 task 0.8 (harness part): Node parity runner against Accounted",
    },
    {
      title: "Foundation modules",
      detail:
        "dev_knowledge+platform, then auth+tenancy+events, then web_shell+integrations_core",
    },
  ],
};

const REPO = "/home/simon/dev/fortknox";
const PORT_WAVE = `${REPO}/docs/port/workflows/port_wave.js`;

const TASK_RESULT = {
  type: "object",
  properties: {
    done: { type: "boolean" },
    merged: { type: "boolean" },
    pr: { type: "string" },
    summary: { type: "string" },
    problems: { type: "array", items: { type: "string" } },
  },
  required: ["done", "merged", "pr", "summary", "problems"],
};
const VERDICT = {
  type: "object",
  properties: {
    ok: { type: "boolean" },
    problems: { type: "array", items: { type: "string" } },
  },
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
              properties: {
                id: { type: "string" },
                layer: { type: "string" },
                files: { type: "number" },
                lines: { type: "number" },
              },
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
  `You are in a fresh worktree of ${REPO}. Run \`git fetch origin\`; if \`origin/${branch}\` exists \`git checkout --detach origin/${branch}\`, else \`git checkout --detach origin/master\`. Push with \`git push origin HEAD:${branch}\` (never master, never force). Run \`scripts/worktree-setup.sh\` once the checkout is in place.`;

const land = (branch) =>
  "When the work is complete and verified: merge origin/master in, push, and run scripts/land.sh to open the PR, wait for CI and merge it (you are authorized: docs/port/PLAN.md 7.1). Fix CI failures on the branch and rerun.";

const TASKS = [
  {
    phase: "Strip",
    branch: "port/strip",
    title: "0.1 strip and rename",
    prompt: `Do task 0.1 of docs/port/PLAN.md section 7.3 using sections 3.1 and 3.2. Remove every Bessel domain module (API packages, models, tests, MCP tools, web routes and components that belong to them), apps/desktop, apps/ios, apps/landing, services/monitor, packages/axi, the iOS/desktop/landing CI workflows, the Swift client generation, and all Bessel Alembic revisions (start an empty history; wave 0.3 adds the baseline). Rename bessel -> fortknox everywhere (package names @fortknox/*, env prefix FORTKNOX_, compose service and image names, CI, settings, docs, hooks; the main checkout path in CLAUDE.md and hooks is ${REPO}). Rewrite README.md and CLAUDE.md for Fortknox (keep Bessel's "How work flows" section, adapted). Copy LICENSE and NOTICE from /home/simon/dev/accounted and make the project AGPL-3.0-or-later. The API must boot with zero domain modules (health, auth, users skeleton, MCP framework with no tools), the web app must build with an empty authenticated shell, scripts/check.sh --full and the remaining tests must pass, make clients must work.`,
  },
  {
    phase: "Baseline",
    branch: "port/db-baseline",
    title: "0.3 DB baseline",
    prompt:
      "Do task 0.3 of docs/port/PLAN.md section 7.3, following section 4.1 point by point. Sources: docs/port/schema/accounted_public_schema.sql, accounted_seed_data.sql, functions.psv, triggers.psv, policies.psv, tables.psv and docs/port/manifest/db_objects.csv. Deliverables: pgvector/pgvector:pg16 in compose files and CI; users table and repointed FKs; schema app with current_user_id/current_company_id/actor_type/actor_label; Alembic revisions 0001_baseline (tables, constraints, indexes, kept SQL functions and triggers via alembic_utils, auth.* and request.jwt.claims references rewritten to app.*) and 0002_reference_data; curated SQLAlchemy models for all 229 tables in services/api/src/api/models/ (Decimal for numeric, str account numbers); docs/port/tools/schema_diff.sh implementing the gate in 4.1 step 9 with its allowlist of documented removals; api.common.db.sanctioned() for SET LOCAL flags and the after_begin hook that sets app.* from the request context; a decision for every python_or_sql_review row of db_objects.csv recorded in docs/port/manifest/status/platform.csv (table db_objects, key, disposition in notes) following the rule in 4.1 step 5, and status rows for every db_objects row this task closes (tables -> done with model path, sql_integrity/sql_keep -> done, drop_rls_helper -> dropped, policies stay todo for module tenancy tests). Port the pg-real tests that exercise integrity triggers that stay in SQL (immutability, period lock, lock date, balance, retention, audit log immutability, document deletion block, voucher uniqueness) as pytest against the migrated DB. Done when alembic upgrade head works on an empty DB, schema_diff.sh is clean, and those tests pass.",
  },
  {
    phase: "Parity",
    branch: "port/parity-harness",
    title: "0.8 parity harness",
    prompt:
      "Build the parity harness of docs/port/PLAN.md section 6 point 2. Create docs/port/tools/parity/: a setup script that makes a disposable copy of /home/simon/dev/accounted under $XDG_CACHE_HOME/fortknox/accounted-parity (git worktree or rsync without .env*), runs npm ci there, and a runner run.mjs that, given an Accounted module path, export name and a fixture JSON ({cases:[{args:[...]}]}), runs the TS function with tsx for each case and writes {cases:[{args, result}]} (Dates and Decimals serialized deterministically). Add services/api/src/api/tests/parity/conftest.py with a loader and a compare helper (Decimal-aware, exact by default). Prove it end to end with src/lib/bookkeeping/ore-rounding.ts and the Math.round(x*100)/100 idiom: record 100k random plus edge values (negatives, .005 boundaries, large amounts) and add api.money.js_round2 plus ore-rounding ports that pass against them. Document usage in docs/port/tools/parity/README.md.",
  },
];

async function runTask(t) {
  let res = await agent(
    `${t.prompt}\n\n${branchSetup(t.branch)}\nCommit as you go. Do not land yet. Return the structured result with merged=false.`,
    {
      label: t.title,
      phase: t.phase,
      schema: TASK_RESULT,
      isolation: "worktree",
    },
  );
  for (let round = 0; round < 3; round++) {
    const v = await agent(
      `Adversarially verify Fortknox port task "${t.title}" on branch ${t.branch}. The task was:\n\n${t.prompt}\n\nThe executor reports: ${JSON.stringify(res)}\n\n${branchSetup(t.branch)} You are read-only: do not push. Check every deliverable named in the task yourself (open the files, run the commands and tests it names, scripts/check.sh --full). Return ok=true only if every deliverable exists and every check passes; otherwise list concrete problems.`,
      {
        label: `verify ${t.title}${round ? ` r${round}` : ""}`,
        phase: t.phase,
        schema: VERDICT,
        isolation: "worktree",
      },
    );
    if (v && v.ok) break;
    if (round === 2)
      return {
        ...res,
        done: false,
        problems: v ? v.problems : ["verifier died"],
      };
    res =
      (await agent(
        `Fix Fortknox port task "${t.title}" on branch ${t.branch}. Task:\n\n${t.prompt}\n\nA verifier found:\n- ${(v ? v.problems : ["verifier died; re-run all checks"]).join("\n- ")}\n\n${branchSetup(t.branch)} Fix everything, commit, push. Return the structured result with merged=false.`,
        {
          label: `fix ${t.title} r${round + 1}`,
          phase: t.phase,
          schema: TASK_RESULT,
          isolation: "worktree",
        },
      )) || res;
  }
  const landed = await agent(
    `${branchSetup(t.branch)}\n\n${land(t.branch)} Return the structured result (done=true, merged, pr).`,
    {
      label: `land ${t.title}`,
      phase: t.phase,
      schema: TASK_RESULT,
      isolation: "worktree",
    },
  );
  return landed || { ...res, merged: false, problems: ["land agent died"] };
}

const results = [];
for (const t of TASKS) {
  phase(t.phase);
  const r = await runTask(t);
  results.push({ task: t.title, ...r });
  if (!r.merged) {
    log(
      `${t.title} did not land; stopping wave 0 here so later tasks do not build on it.`,
    );
    return { results, stopped_at: t.title }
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
    `In ${REPO} run \`git pull --ff-only\` on master (read-only otherwise) and then \`python3 docs/port/tools/wave_args.py 0 ${group.map((m) => `--module ${m}`).join(" ")}\`. Return its JSON output exactly as structured data.`,
    {
      label: `args ${group.join("+")}`,
      phase: "Foundation modules",
      schema: WAVE_ARGS,
      effort: "low",
    },
  );
  if (!waveArgs) return { results, stopped_at: group.join('+') }
  const r = await workflow({ scriptPath: PORT_WAVE }, waveArgs);
  results.push({ group, result: r });
  const notLanded = ((r && r.modules) || [])
    .filter((m) => !m.land || !m.land.merged)
    .map((m) => m.id);
  if (notLanded.length) {
    log(
      `Not landed: ${notLanded.join(", ")}. Stopping wave 0; fix and resume.`,
    );
    return { results, stopped_at: group.join('+'), not_landed: notLanded }
  }
}
return { results, done: true }
