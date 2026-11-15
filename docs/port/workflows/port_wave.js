export const meta = {
  name: "fortknox-port-wave",
  description:
    "Port one wave of Accounted modules into Fortknox: per chunk port, adversarial verify, fix; then module gate and land",
  whenToUse:
    "Run with args from `python3 docs/port/tools/wave_args.py <wave>` after the previous wave has landed on master",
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

// args: {wave: number, modules: [{id: string, chunks: [{id, layer, files, lines}]}]}
const REPO = "/home/simon/dev/fortknox";
const MAX_FIX_ROUNDS = 2;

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

const portPrompt = (
  module,
  chunk,
  extra,
) => `Port chunk \`${chunk.id}\` (module \`${module}\`, layer ${chunk.layer}, ${chunk.files} files, ~${chunk.lines} lines) of Accounted into Fortknox.

${checkout(module)}

Follow docs/port/EXECUTOR.md exactly; docs/port/PLAN.md sections 1 and 4 are binding. The chunk's files are the rows of docs/port/manifest/files.csv with chunk == ${chunk.id}; the module brief is docs/port/modules/${module}.md.
${extra ? `\nThis is a fix round. A verifier found these problems with the chunk as it is on origin/port/${module}; fix all of them:\n- ${extra.join("\n- ")}\n` : ""}
Finish with the manifest updated, scripts/check.sh green, the module's tests green, committed and pushed. Return the structured result.`;

const verifyPrompt = (
  module,
  chunk,
  result,
) => `Adversarially verify the port of chunk \`${chunk.id}\` (module \`${module}\`) of Accounted (/home/simon/.cache/fortknox/accounted-src) into Fortknox. The porter claims: ${JSON.stringify(result)}.

${checkout(module)} Do not push anything; you are read-only.

Assume the port is incomplete until you have checked it yourself:
1. For every row of docs/port/manifest/files.csv with chunk == ${chunk.id}: open the TS source and the Python/web target named in notes. Every exported function, route method, branch, error message, rounding step and edge case must exist in the target with the same behavior. Rows marked dropped/replaced need a reason that holds up against PLAN.md.
2. Tests: for every original test file of the chunk, count original cases and ported cases; spot-check that expected values are identical. Parity fixtures must exist for accounting/tax/report/format outputs.
3. Run scripts/check.sh and \`cd services/api && FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/${module} -q -n auto\` (and web typecheck/vitest for web chunks). Any failure is a problem.
Deviations approved in docs/port/RULINGS.md are not problems, and "needs the user's decision" is never an acceptable state: if you find an open question, name the answer RULINGS.md and PLAN.md imply as the fix.
4. Check the rules in EXECUTOR.md "Rules that bite" (Decimal money, engine-only journal writes, sanctioned flags, string account numbers, no unlisted deps, scoped tenancy).
Return ok=true only if nothing is missing or wrong. List each problem concretely (file, function, what is missing or different).`;

async function runChunk(module, chunk) {
  let result = await agent(portPrompt(module, chunk), {
    label: `port ${chunk.id}`,
    phase: "Port",
    schema: CHUNK_RESULT,
    isolation: "worktree",
  });
  if (!result)
    return { chunk: chunk.id, status: "blocked", issues: ["porter died"] };
  for (let round = 0; round <= MAX_FIX_ROUNDS; round++) {
    const verdict = await agent(verifyPrompt(module, chunk, result), {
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
      (await agent(portPrompt(module, chunk, verdict.problems), {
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
) => `Module gate for \`${module}\` of the Accounted -> Fortknox port. Chunk results: ${JSON.stringify(results.map((r) => ({ chunk: r.chunk, status: r.status, issues: r.issues })))}.

${checkout(module)}

1. Run \`python3 docs/port/tools/inventory.py\` and list every row in docs/port/manifest/{files,routes,pages,mcp_tools,crons,events,tests,db_objects}.csv with module == ${module} whose status is still todo. Close those you can by porting them now (follow docs/port/EXECUTOR.md), others must be blocked by an open stub in manifest/stubs.csv owned by a module that has not landed on master yet (a later wave, or a later group of this wave). Such blocked rows do not fail the gate.
2. Replace every PortStub owned by ${module} (manifest/stubs.csv owner_module == ${module}) with the real port and close those stubs with \`stubs\` rows in manifest/status/${module}.csv.
3. Run the full module suite, scripts/check.sh --full and make check-clients; fix failures.
4. For modules with web pages, start the API (port ${8140 + index}) and web dev server (port ${3040 + index}) with dev auth and use the run skill to load each of the module's pages (manifest/pages.csv) with a seeded company; fix pages that error.
5. If this is a wave-0 module, also deliver the cross-cutting pieces docs/port/PLAN.md section 4 assigns to it (platform: 4.3 money, 4.6; auth: 4.4; tenancy: 4.2 incl. CompanyScoped hook, unscoped guard and the generic cross-tenant test; events: 4.5 incl. all 45 crons wired to placeholder actors with stubs; web_shell: 4.7; integrations_core: 4.8) and meet the "Done when" column of its task in PLAN 7.3.
6. Commit and push to port/${module}.
Return ok=true only when steps 1-5 hold (rows blocked as in step 1 are fine); otherwise list what remains. Never fail the gate on a question for the user: decide it per docs/port/RULINGS.md and record it.`;

const landPrompt = (
  module,
) => `Land branch port/${module} of Fortknox (${REPO}) into master. You are authorized to merge without asking (docs/port/PLAN.md 7.1).

You are in a fresh worktree of ${REPO}. Run \`git fetch origin\` and \`git checkout -B port/${module} origin/port/${module}\` (scripts/land.sh needs a named branch, not a detached HEAD), then scripts/worktree-setup.sh.

Merge origin/master into it. Resolve conflicts: generated files (services/api/openapi.json, packages/client/src) by taking either side and running \`make clients\`; manifest: generated CSVs by taking either side and rerunning \`python3 docs/port/tools/inventory.py\` (statuses live in manifest/status/<module>.csv, which do not conflict); Alembic by repointing this branch's first new revision's down_revision to master's head. Push, then run scripts/land.sh (it opens the PR, waits for CI, merges, waits for the deploy job if any). Run scripts/land.sh in the foreground with the longest Bash timeout (600000 ms); it is idempotent, so if a call times out just run it again. Do not return until \`/usr/bin/gh pr view --json state\` says MERGED (or you have a concrete failure you could not fix); never return while land.sh is still running. If CI fails, fix on the branch and rerun land.sh. Never force-push. After it merged, run \`scripts/worktree-prune.sh --remove\` to remove finished worktrees.`;

const modules = (args && args.modules) || [];
if (!modules.length) {
  log("No pending chunks for this wave (all done in manifest/chunks.csv).");
  return { wave: args && args.wave, modules: [] }
}
log(
  `Wave ${args.wave}: ${modules.length} modules, ${modules.reduce((n, m) => n + m.chunks.length, 0)} chunks`,
);

const gated = await pipeline(
  modules,
  (mod) => runModule(mod),
  async (done, _mod, index) => {
    let verdict = null;
    for (let round = 0; round < 2; round++) {
      verdict = await agent(gatePrompt(done.id, done.results, index), {
        label: `gate ${done.id}${round ? " r1" : ""}`,
        phase: "Gate",
        schema: VERDICT,
        isolation: "worktree",
      });
      if (verdict && verdict.ok) break;
    }
    return { ...done, gate: verdict };
  },
);

// Barrier on purpose: landing touches master, so modules land one at a time.
phase("Land");
const landed = [];
for (const m of gated.filter(Boolean)) {
  if (!m.gate || !m.gate.ok) {
    log(
      `${m.id}: gate not green, not landing (${m.gate ? m.gate.problems.length : "no"} problems)`,
    );
    landed.push({
      id: m.id,
      merged: false,
      problems: m.gate ? m.gate.problems : ["gate agent died"],
    });
    continue;
  }
  const r = await agent(landPrompt(m.id), {
    label: `land ${m.id}`,
    phase: "Land",
    schema: LAND_RESULT,
    isolation: "worktree",
  });
  landed.push({
    id: m.id,
    ...(r || { merged: false, problems: ["land agent died"] }),
  });
}

return {
  wave: args.wave,
  modules: gated.filter(Boolean).map((m) => ({
    id: m.id,
    chunks: m.results.map((r) => ({ chunk: r.chunk, status: r.status, issues: r.issues })),
    gate: m.gate,
    land: landed.find((l) => l.id === m.id),
  })),
}
