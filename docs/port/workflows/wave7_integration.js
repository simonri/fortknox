export const meta = {
  name: "fortknox-wave7-integration",
  description:
    "Final wave of the Accounted -> Fortknox port: stub burn-down, end-to-end journeys, parity sweep, completeness gates, production compose and hand-off",
  whenToUse: "After waves 0-6 have landed on master",
  phases: [
    {
      title: "Stubs",
      detail: "replace every remaining PortStub, unskip needs_stub tests",
    },
    {
      title: "Journeys",
      detail: "end-to-end journeys from PLAN 7.4, one agent each",
    },
    { title: "Parity", detail: "full golden + DB-level parity sweep" },
    {
      title: "Gates",
      detail: "manifest --require-done, schema diff, completeness critic",
    },
    { title: "Ship", detail: "production compose, deploy workflow, STATUS.md" },
  ],
};

const REPO = "/home/simon/dev/fortknox";
const RESULT = {
  type: "object",
  properties: {
    ok: { type: "boolean" },
    summary: { type: "string" },
    problems: { type: "array", items: { type: "string" } },
  },
  required: ["ok", "summary", "problems"],
};
const setup = (branch) =>
  `You are in a fresh worktree of ${REPO}. \`git fetch origin\`; check out \`origin/${branch}\` detached if it exists, else \`origin/master\` detached. Push with \`git push origin HEAD:${branch}\` (never master, never force). Run scripts/worktree-setup.sh. Follow docs/port/PLAN.md and docs/port/EXECUTOR.md. Statuses go to docs/port/manifest/status/integration.csv.`;
const landIt =
  "When everything you were asked for holds: merge origin/master in, push, then create a local branch with the same name as the remote branch you pushed to (`git checkout -B <that branch>`; scripts/land.sh refuses a detached HEAD) and run scripts/land.sh (authorized by PLAN 7.1); fix CI until it merges, Run scripts/land.sh in the foreground with the longest Bash timeout (600000 ms); it is idempotent, so if a call times out just run it again. Do not return until `/usr/bin/gh pr view --json state` says MERGED (or you have a concrete failure you could not fix); never return while land.sh is still running. then run `scripts/worktree-prune.sh --remove`.";

async function step(title, phaseName, branch, prompt, verify = true) {
  for (let round = 0; round < 3; round++) {
    const r = await agent(
      `${prompt}\n\n${setup(branch)}\n${landIt}\nReturn ok=true only if it landed and every check passed.`,
      {
        label: `${title}${round ? ` r${round}` : ""}`,
        phase: phaseName,
        schema: RESULT,
        isolation: "worktree",
      },
    );
    if (!r) continue;
    if (!verify || !r.ok) {
      if (r.ok) return r;
      log(`${title}: ${r.problems.length} problems, retrying`);
      prompt = `${prompt}\n\nThe previous attempt left these problems:\n- ${r.problems.join("\n- ")}`;
      continue;
    }
    const v = await agent(
      `Adversarially verify on origin/master of ${REPO} that this was fully done: "${prompt.slice(0, 1500)}". Executor says: ${JSON.stringify(r)}. Run the relevant commands yourself, read-only. Return ok=true only if it holds.`,
      {
        label: `verify ${title}`,
        phase: phaseName,
        schema: RESULT,
        isolation: "worktree",
      },
    );
    if (v && v.ok) return r;
    prompt = `${prompt}\n\nA verifier found:\n- ${(v ? v.problems : ["verifier died"]).join("\n- ")}`;
  }
  return { ok: false, summary: `${title} did not converge`, problems: [] };
}

const out = {};

phase("Stubs");
out.stubs = await step(
  "stub burn-down",
  "Stubs",
  "port/integration-stubs",
  "Burn down docs/port/manifest/stubs.csv: for every open stub, port the real implementation into its owner module (the TS source is in the row), close it in the status overlay, remove the PortStub; then remove the needs_stub markers and make those tests pass. Then fix every finding still listed in docs/port/RESIDUALS.md, with tests, deleting each entry as you fix it. Done when RESIDUALS.md has no entries left, `grep -rn PortStub services apps packages` finds nothing outside the PortStub class itself and stubs.csv has no open rows.",
);

phase("Journeys");
const JOURNEYS = [
  "sign up (dev auth) and onboard an aktiebolag and an enskild firma, incl. fiscal year options and BAS seeding",
  "import a SIE4 file from Accounted test fixtures and compare trial balance with the file",
  "bank sync with the fake Enable Banking, categorize with rules and the AI fake, auto-reconcile (4 passes)",
  "create an invoice with mixed VAT, send by email (Mailpit) and Peppol (fake Qvalia), register payment, check the bookings",
  "supplier invoice via the invoice inbox (email intake), approve, create a betalfil (pain.001) and book the payment",
  "salary run for two employees, payslips (PDF + public link), AGI XML, salary journal",
  "VAT declaration for a quarter, eSKD file, settlement booking",
  "year-end closing for an aktiebolag with periodiseringsfond and annual report (iXBRL), then SIE export",
  "MCP: connect with an API key, the agent stages a journal entry via gnubok_* tools, a human approves it in the web UI",
  "byra consultant with two client companies: portfolio view, switching companies, cross-tenant isolation",
  "Stripe subscription upgrade with the test-mode fake, entitlements and trial expiry",
  "storno and inline rattelse of a posted entry, period lock and lock date refusals, voucher gap explanation",
];
out.journeys = await parallel(
  JOURNEYS.map(
    (j, i) => () =>
      step(
        `journey ${i + 1}`,
        "Journeys",
        `port/journey-${i + 1}`,
        `End-to-end journey: ${j}. Write it as an automated test (API-level pytest in services/api/src/api/tests/e2e/ plus a browser check with the run skill against API on port ${8130 + i} and web on ${3030 + i}). Fix every bug the journey exposes in the owning module (smallest fix, behavior per Accounted). The test must be green in CI.`,
      ),
  ),
);

phase("Parity");
out.parity = await step(
  "parity sweep",
  "Parity",
  "port/integration-parity",
  `Run every parity fixture under services/api/src/api/tests/parity and add the DB-level parity of PLAN section 6 point 2: seed three SIE samples from Accounted's tests into the Accounted replay DB (docs/port/schema README explains how to rebuild it) and into Fortknox, then compare trial balance, general ledger, balance sheet, income statement, VAT declaration and SRU output row by row. Every difference is a bug in the port: fix it.`,
);

phase("Gates");
out.gates = await step(
  "completeness gates",
  "Gates",
  "port/integration-gates",
  `Make \`python3 docs/port/tools/inventory.py --accounted /home/simon/.cache/fortknox/accounted-f55bc8614 --require-done\` (the pinned tree of docs/port/PIN) and docs/port/tools/schema_diff.sh pass, except rows with status held: they wait for the user's decision, so list them in your result and never port or close them. For every row still open, port it (EXECUTOR.md) or, if it truly no longer applies, mark it dropped/replaced with a reason that PLAN.md supports. Then act as a completeness critic: compare Accounted's navigation (src/lib/navigation), settings sections, MCP tool list and /api/v1 OpenAPI against Fortknox and list anything a user of Accounted could do that a Fortknox user cannot; port each.`,
);

phase("Ship");
out.ship = await step(
  "production",
  "Ship",
  "port/integration-ship",
  "Do PLAN section 7.4 points 5 and 6: docker-compose.prod.yml for api, worker, scheduler, web, postgres (pgvector), redis, MinIO optional, public Traefik routers for app. and api. subdomains of FORTKNOX_DOMAIN; .github/workflows/deploy.yml building and pushing ghcr.io/simonri/fortknox-* images; docs/operations.md with backup/restore; bring the prod compose up locally with dev credentials and run the journey tests against it; write docs/port/STATUS.md listing what is live locally and the section 9 switch-on checklist with the exact env vars each item needs.",
);

return out
