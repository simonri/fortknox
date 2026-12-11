export const meta = {
  name: "fortknox-port-wave",
  description:
    "Port one wave of Accounted modules into Fortknox: per chunk port, adversarial verify, fix; then module gate and land",
  whenToUse:
    "Run with args from `python3 docs/port/tools/wave_args.py <wave> --accounted <pinned tree>` after the previous wave has landed on master",
  phases: [
    {
      title: "Port",
      detail: "one sequential chain of chunks per module, modules in parallel",
    },
    { title: "Gate", detail: "module-level completeness and test gate" },
    {
      title: "Land",
      detail:
        "serial merge of each module branch into master via scripts/land.sh",
    },
  ],
};

// args: {wave: number, partsDir?: string, modules: [{id: string, chunks: [{id, layer, files, lines, parts?: string[][] | number}]}]}
// parts (wave_args.py --part-lines): a big chunk's row keys split into lists, each ported by a fresh agent, because an
// agent's cost grows with the square of its session's length. A module with no chunks is only gated and landed.
const REPO = "/home/simon/dev/fortknox";
// The pinned Accounted tree: keep in step with docs/port/PIN (head). Never accounted-src (RULINGS ruling 15).
const PIN = { base: "b0b481b9d", head: "f55bc8614" };
const ACC = `/home/simon/.cache/fortknox/accounted-${PIN.head}`;
const GIT_SRC = "/home/simon/.cache/fortknox/accounted-src";
const INVENTORY = `python3 docs/port/tools/inventory.py --accounted ${ACC}`;
// Delta and schema chunks (a re-pin's) list their rows in manifest/delta.csv; the others are files.csv rows.
const isDelta = (chunk) => chunk.layer === "delta" || chunk.layer === "schema";
const chunkRows = (chunk) =>
  chunk.layer === "schema"
    ? `rows of docs/port/manifest/delta.csv with chunk == ${chunk.id} (follow EXECUTOR.md "Schema chunks": each row is a DB object; its head definition is in docs/port/schema/accounted_public_schema.sql, the migrations that changed it are the ones in ${ACC}/supabase/migrations that are not in /home/simon/.cache/fortknox/accounted-${PIN.base}/supabase/migrations, and Fortknox's current version is in services/api/migrations and services/api/src/api/models)`
    : chunk.layer === "delta"
      ? `rows of docs/port/manifest/delta.csv with chunk == ${chunk.id} (follow EXECUTOR.md "Delta chunks": for each row read \`git -C ${GIT_SRC} diff ${PIN.base} ${PIN.head} -- <path>\` and the file in ${ACC}, and bring the existing Fortknox port to head)`
      : `rows of docs/port/manifest/files.csv with chunk == ${chunk.id}`;
// One fix round: a second one rarely closed what the first could not, and the gate sweeps up what is left.
const MAX_FIX_ROUNDS = 1;
// At most this many agents run at once: each runs a Claude process, test suites, tsc and dev servers, and a wave's
// modules all running in parallel ran a 32 GB machine out of memory (with services/api/conftest.py's test slots).
const MAX_AGENTS = 5;
let running = 0;
const waiting = [];
async function limited(prompt, opts) {
  while (running >= MAX_AGENTS) await new Promise((resolve) => waiting.push(resolve));
  running++;
  try {
    return await agent(prompt, opts);
  } finally {
    running--;
    const next = waiting.shift();
    if (next) next();
  }
}
// Only the riskiest layers get an adversarial review (the user's choice, 2026-12-07); web, tests, script, package
// and knowledge chunks rely on the module gate's suite, check.sh and page loads.
const REVIEWED_LAYERS = new Set(["api", "schema", "delta"]);

const CHUNK_RESULT = {
  type: "object",
  properties: {
    chunk: { type: "string" },
    status: { type: "string", enum: ["done", "partial", "blocked"] },
    files_closed: { type: "number" },
    files_total: { type: "number" },
    cases_ported: { type: "number" },
    cases_original: { type: "number" },
    stubs_added: { type: "array", items: { type: "string" } },
    commit: { type: "string" },
    issues: { type: "array", items: { type: "string" } },
  },
  required: [
    "chunk",
    "status",
    "files_closed",
    "files_total",
    "cases_ported",
    "cases_original",
    "stubs_added",
    "commit",
    "issues",
  ],
};

const VERDICT = {
  type: "object",
  properties: {
    ok: { type: "boolean" },
    problems: { type: "array", items: { type: "string" } },
  },
  required: ["ok", "problems"],
};

const LAND_RESULT = {
  type: "object",
  properties: {
    merged: { type: "boolean" },
    pr: { type: "string" },
    problems: { type: "array", items: { type: "string" } },
  },
  required: ["merged", "pr", "problems"],
};

const checkout = (module) =>
  `Git setup (you are in a fresh worktree of ${REPO}): run \`git fetch origin\`. If \`origin/port/${module}\` exists run \`git checkout --detach origin/port/${module}\`, otherwise \`git checkout --detach origin/master\`. Then run \`git merge --no-edit origin/master\` so you work against the current plan, RULINGS.md and EXECUTOR.md (resolve conflicts as the land step describes). Push your commits with \`git push origin HEAD:port/${module}\` (never to master, never force). Then run \`scripts/worktree-setup.sh\`. Read docs/port/RULINGS.md before anything else: its rulings are binding and nothing waits for the user.`;

// Keeps sessions short: every tool result stays in the context of every later turn.
const LEAN = `Keep your context lean, since every tool result is re-read on every later turn: read files in the ranges you need (sed -n, or Read with offset and limit) rather than whole, use grep -c or grep -l before printing matches, pipe test and check output through \`tail -40\` (rerun one failing test verbosely if needed), and never print DECISIONS.md, FOLLOWUPS.md or RESIDUALS.md whole (grep them; append with a heredoc).`;

// A porter killed mid-chunk (usage limit) must not lose its work: checkpoint, and pick up a predecessor's checkpoints.
const checkpoint = (chunk) =>
  `Checkpoint as you go: after every few rows you finish, close them in docs/port/manifest/status/<module>.csv, commit (\`port(<module>): wip ${chunk.id}\`) and push. Before starting, look at \`git log --oneline origin/master..HEAD\` and the status file: rows of this chunk an earlier attempt already closed are done; continue with the rest.`;

const partCount = (chunk) => (Array.isArray(chunk.parts) ? chunk.parts.length : chunk.parts);
const partKeys = (chunk, part) =>
  Array.isArray(chunk.parts)
    ? `the rows with these keys (and the test files that cover them): ${chunk.parts[part].join(", ")}`
    : `the rows whose keys are list ${part} (0-based) of the JSON array in ${args.partsDir}/${chunk.id}.json (and the test files that cover them)`;

const partScope = (chunk, part) =>
  part === undefined
    ? ""
    : `\nThis chunk is split into ${partCount(chunk)} parts, each ported by its own agent. You port part ${part + 1} only: ${partKeys(chunk, part)}; leave the rest to the other parts.${part === partCount(chunk) - 1 ? " As the last part, also close any of the chunk's rows no part lists (for example test files an earlier part left open) and the chunks.csv row once every row of the chunk is closed." : " Do not close the chunks.csv row; the last part does."}\n`;

const portPrompt = (
  module,
  chunk,
  extra,
  part,
) => `Port chunk \`${chunk.id}\` (module \`${module}\`, layer ${chunk.layer}, ${chunk.files} files, ~${chunk.lines} lines) of Accounted into Fortknox.

${checkout(module)}

Follow docs/port/EXECUTOR.md exactly; docs/port/PLAN.md sections 1 and 4 are binding. The Accounted source is the pinned tree ${ACC} (read-only; never fetch, pull or check out Accounted, RULINGS ruling 15). The chunk's rows are the ${chunkRows(chunk)}; the module brief is docs/port/modules/${module}.md. ${partScope(chunk, part)}
${checkpoint(chunk)}

${LEAN}
${extra ? `\nThis is a fix round. A verifier found these problems with the chunk as it is on origin/port/${module}; fix all of them (only these; the rest of the chunk is done):\n- ${extra.join("\n- ")}\n` : ""}
Finish with the manifest updated, scripts/check.sh green, the module's tests green, committed and pushed. Return the structured result.`;

const verifyPrompt = (
  module,
  chunk,
  result,
) => `Adversarially verify the port of chunk \`${chunk.id}\` (module \`${module}\`) of Accounted (the pinned tree ${ACC}) into Fortknox. The porter claims: ${JSON.stringify(result)}.

${checkout(module)} Do not push anything; you are read-only.

Assume the port is incomplete until you have checked it yourself:
1. For every one of the chunk's ${chunkRows(chunk)}: open the TS source and the Python/web target named in notes. Every exported function, route method, branch, error message, rounding step and edge case must exist in the target with the same behavior. Rows marked dropped/replaced need a reason that holds up against PLAN.md.${isDelta(chunk) ? ` This is a ${chunk.layer} chunk: check every hunk of each row's upstream diff (${PIN.base}..${PIN.head}) against the Fortknox port, that ports of files deleted upstream are removed or re-homed, that schema changes are new Alembic revisions on master's single head (no edited migration) with integrity tests for trigger and kept-function changes, and that every row is closed (no row left \`delta\`).` : ""}
2. Tests: for every original test file of the chunk, count original cases and ported cases; spot-check that expected values are identical. Parity fixtures must exist for accounting/tax/report/format outputs.
3. Run scripts/check.sh and \`cd services/api && FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/${module} -q -n auto\` (and web typecheck/vitest for web chunks). Any failure is a problem.
Deviations approved in docs/port/RULINGS.md are not problems, and "needs the user's decision" is never an acceptable state: if you find an open question, name the answer RULINGS.md and PLAN.md imply as the fix.
4. Check the rules in EXECUTOR.md "Rules that bite" (Decimal money, engine-only journal writes, sanctioned flags, string account numbers, no unlisted deps, scoped tenancy).
${LEAN}
Return ok=true only if nothing is missing or wrong. List each problem concretely (file, function, what is missing or different).`;

async function runChunk(module, chunk) {
  let result = null;
  const parts = chunk.parts ? [...Array(partCount(chunk)).keys()] : [undefined];
  const issues = [];
  for (const part of parts) {
    const r = await limited(portPrompt(module, chunk, null, part), {
      label: `port ${chunk.id}${part === undefined ? "" : ` p${part + 1}`}`,
      phase: "Port",
      schema: CHUNK_RESULT,
      isolation: "worktree",
    });
    if (!r)
      return {
        chunk: chunk.id,
        status: "blocked",
        issues: [...issues, `porter died${part === undefined ? "" : ` on part ${part + 1}`}`],
      };
    issues.push(...r.issues);
    result = { ...r, chunk: chunk.id, issues: [...issues] };
  }
  if (!REVIEWED_LAYERS.has(chunk.layer)) return { ...result, verified: false };
  for (let round = 0; round <= MAX_FIX_ROUNDS; round++) {
    const verdict = await limited(verifyPrompt(module, chunk, result), {
      label: `verify ${chunk.id}${round ? ` r${round}` : ""}`,
      phase: "Port",
      schema: VERDICT,
      isolation: "worktree",
    });
    if (!verdict || verdict.ok)
      return { ...result, verified: Boolean(verdict) };
    if (round === MAX_FIX_ROUNDS)
      return {
        ...result,
        status: "partial",
        issues: [...result.issues, ...verdict.problems],
      };
    log(
      `${chunk.id}: ${verdict.problems.length} problems, fix round ${round + 1}`,
    );
    result =
      (await limited(portPrompt(module, chunk, verdict.problems), {
        label: `fix ${chunk.id} r${round + 1}`,
        phase: "Port",
        schema: CHUNK_RESULT,
        isolation: "worktree",
      })) || result;
  }
  return result;
}

async function runModule(mod) {
  const results = [];
  for (const chunk of mod.chunks) {
    const r = await runChunk(mod.id, chunk);
    results.push(r);
    log(`${mod.id}: ${chunk.id} -> ${r.status}`);
  }
  return { id: mod.id, results };
}

const gatePrompt = (
  module,
  results,
  index,
  schemaOnly,
) => schemaOnly ? schemaGatePrompt(module, results) : `Module gate for \`${module}\` of the Accounted -> Fortknox port. Chunk results: ${JSON.stringify(results.map((r) => ({ chunk: r.chunk, status: r.status, issues: r.issues })))}.

${checkout(module)}

1. Run \`${INVENTORY}\` and list every row in docs/port/manifest/{files,routes,pages,mcp_tools,crons,events,tests,db_objects}.csv with module == ${module} whose status is still todo or delta. Rows with status held wait for the user: leave them. Close those you can by porting them now (follow docs/port/EXECUTOR.md), others must be blocked by an open stub in manifest/stubs.csv owned by a module that has not landed on master yet (a later wave, or a later group of this wave). Such blocked rows do not fail the gate.
2. Replace every PortStub owned by ${module} (manifest/stubs.csv owner_module == ${module}) with the real port and close those stubs with \`stubs\` rows in manifest/status/${module}.csv.
3. Run the full module suite, scripts/check.sh --full and make check-clients; fix failures.
4. For modules with web pages, start the API (port ${8140 + index}) and web dev server (port ${3040 + index}) with dev auth and use the run skill to load each of the module's pages (manifest/pages.csv) with a seeded company; fix pages that error. Stop both servers when you are done (kill the processes you started), so they do not hold memory after you return.
5. If this is a wave-0 module, also deliver the cross-cutting pieces docs/port/PLAN.md section 4 assigns to it (platform: 4.3 money, 4.6; auth: 4.4; tenancy: 4.2 incl. CompanyScoped hook, unscoped guard and the generic cross-tenant test; events: 4.5 incl. all 45 crons wired to placeholder actors with stubs; web_shell: 4.7; integrations_core: 4.8) and meet the "Done when" column of its task in PLAN 7.3.
6. Commit and push to port/${module}.
Return ok=true only when steps 1-5 hold (rows blocked as in step 1 are fine); otherwise list what remains. Never fail the gate on a question for the user: decide it per docs/port/RULINGS.md and record it.`;

// The schema pass of a re-pin (wave_args.py 0 while platform.schema chunks are open): only those chunks' rows.
const schemaGatePrompt = (
  module,
  results,
) => `Schema gate for the platform.schema chunks of the Accounted re-pin (${PIN.base}..${PIN.head}). Chunk results: ${JSON.stringify(results.map((r) => ({ chunk: r.chunk, status: r.status, issues: r.issues })))}.

${checkout(module)}

1. Run \`${INVENTORY}\` and list every row of docs/port/manifest/delta.csv whose chunk is a platform.schema chunk and whose db_objects status is not closed. Port each now (EXECUTOR.md "Schema chunks"). Rows with status held wait for the user: leave them.
2. \`cd services/api && uv run alembic heads\` shows one head, and \`alembic upgrade head\` works on an empty database; no existing migration was edited.
3. Run the full API suite (\`uv run task test\`, including tests/test_models.py and tests/integrity), scripts/check.sh --full and make check-clients; fix failures.
4. Commit and push to port/${module}.
Return ok=true only when steps 1-3 hold; otherwise list what remains. Never fail the gate on a question for the user: decide it per docs/port/RULINGS.md and record it.`;

const landPrompt = (
  module,
) => `Land branch port/${module} of Fortknox (${REPO}) into master. You are authorized to merge without asking (docs/port/PLAN.md 7.1).

You are in a fresh worktree of ${REPO}. Run \`git fetch origin\` and \`git checkout -B port/${module} origin/port/${module}\` (scripts/land.sh needs a named branch, not a detached HEAD), then scripts/worktree-setup.sh.

Merge origin/master into it. Resolve conflicts: generated files (services/api/openapi.json, packages/client/src) by taking either side and running \`make clients\`; manifest: generated CSVs by taking either side and rerunning \`${INVENTORY}\` (statuses live in manifest/status/<module>.csv, which do not conflict); Alembic by repointing this branch's first new revision's down_revision to master's head. Push, then run scripts/land.sh (it opens the PR, waits for CI, merges, waits for the deploy job if any). land.sh takes 20-60 minutes (full checks, then CI), longer than one Bash call, so start it detached and wait on it in foreground calls: \`nohup scripts/land.sh > /tmp/land-${module}.log 2>&1 & echo $! > /tmp/land-${module}.pid\`, then repeat \`timeout 540 tail --pid=$(cat /tmp/land-${module}.pid) -f /dev/null; tail -5 /tmp/land-${module}.log\` (Bash timeout 600000 ms) until the process has exited. Never use run_in_background for it and never end your turn while it runs: the process dies with you. It is idempotent, so after a failure fix and start it again. Do not return until \`/usr/bin/gh pr view --json state\` says MERGED (or you have a concrete failure you could not fix); never return while land.sh is still running. If CI fails, fix on the branch and rerun land.sh. Never force-push. After it merged, run \`scripts/worktree-prune.sh --remove\` to remove finished worktrees.`;

const modules = (args && args.modules) || [];
if (!modules.length) {
  log("No pending chunks for this wave (all done in manifest/chunks.csv).");
  return { wave: args && args.wave, modules: [] }
}
log(
  `Wave ${args.wave}: ${modules.length} modules, ${modules.reduce((n, m) => n + m.chunks.length, 0)} chunks`,
);

// Land each module as soon as its gate is green, one at a time (landing touches master): a module that finished
// early reaches master before a later usage limit can strand it.
let landQueue = Promise.resolve();
const landed = [];
const landModule = (m) => {
  landQueue = landQueue.then(async () => {
    if (!m.gate || !m.gate.ok) {
      log(`${m.id}: gate not green, not landing (${m.gate ? m.gate.problems.length : "no"} problems)`);
      landed.push({ id: m.id, merged: false, problems: m.gate ? m.gate.problems : ["gate agent died"] });
      return;
    }
    const r = await limited(landPrompt(m.id), {
      label: `land ${m.id}`,
      phase: "Land",
      schema: LAND_RESULT,
      isolation: "worktree",
    });
    landed.push({ id: m.id, ...(r || { merged: false, problems: ["land agent died"] }) });
  });
  return landQueue;
};

const gated = await pipeline(
  modules,
  (mod) => runModule(mod),
  async (done, _mod, index) => {
    let verdict = null;
    for (let round = 0; round < 2; round++) {
      const schemaOnly = done.results.every((r) => String(r.chunk).includes(".schema."));
      verdict = await limited(gatePrompt(done.id, done.results, index, schemaOnly), {
        label: `gate ${done.id}${round ? " r1" : ""}`,
        phase: "Gate",
        schema: VERDICT,
        isolation: "worktree",
      });
      if (verdict && verdict.ok) break;
    }
    const gatedModule = { ...done, gate: verdict };
    await landModule(gatedModule);
    return gatedModule;
  },
);

await landQueue;

return {
  wave: args.wave,
  modules: gated.filter(Boolean).map((m) => ({
    id: m.id,
    chunks: m.results.map((r) => ({ chunk: r.chunk, status: r.status, issues: r.issues })),
    gate: m.gate,
    land: landed.find((l) => l.id === m.id),
  })),
}
