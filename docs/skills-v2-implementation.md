<!-- Carried from Accounted's docs/skills-v2-implementation.md (dev_knowledge.knowledge.03): three sections verbatim, the rest not carried. -->

# Skills v2 implementation

> **Carried from Accounted.** Accounted's implementation note for contextual AI handoff, company and firm skill instructions, community skills and the live registry kill switch (scope: Accounted's `dev_docs/skills_plan_v2.md` minus receipt hunting; Claude as primary client). The three sections below describe behavior and decisions the agent module ports as they are (PLAN §1 decision 1): the handoff contents, the 200-record selection cap, the tenancy and authorization rules for private bodies, the retrieval evidence (24 hours, 100 retrievals), the 60,500-token `tools/list` ceiling and the immutable submissions. Not carried, because they record one Accounted session's state rather than behavior: the worktree and branch details, the delivery checklist, the verification evidence (test counts, staging migration hashes), "Try it locally" and "Activation still required" (who reviews, deploys and schedules what at Accounted).
>
> In Fortknox: the code is the agent module's (`src/lib/agent-skills`, `src/lib/ai-handoff`, `scripts/skills-admin.ts`, the community skills sync), MCP tool names keep `accounted_*`/`gnubok_*` (PLAN §1 decision 2), and the registry the community flow reads and writes is carried in [`registry/`](../registry/README.md). The `loop-skill-review` skill named in Accounted's activation list was dropped with the other `loop-*` skills (PLAN §5 dev_knowledge); who reviews community submissions for Fortknox is the agent port's decision.

## What is available locally

The shared handoff appears on the transaction inbox, VAT report, reconciliation/month close, year-end and payroll, as well as dashboard worklist tasks. It carries company identity, the selected period and account where applicable, distinct bank/skattekonto record IDs, and optional user instructions. Selections over 200 records fail visibly rather than being truncated. An empty explicit selection never means all records.

The dialog previews an editable, detailed prompt and the relevant catalog metadata. The AI gets current skill bodies from MCP, not a copied snapshot. Claude is first and preferred when connected; ChatGPT and Grok use the same copy/open-site flow. Claude Code and Codex can use the copied prompt in an MCP-connected session. Custom application deep links are not shipped without local verification; no accounting context is placed in an external URL.

`/skills` exposes Accounted workflows, catalog additions, private company/firm instructions and community entries. Company instructions and firm instructions are additive to existing agent profiles. Team instructions inherit into the firm's companies, but only firm administrators may edit them. Submitted text is immutable; withdrawal preserves its audit evidence. Sharing requests stay in the database until a human reviewer prepares a public PR.

Private MCP bodies require an authenticated, authorized tenant key with `agent:read`. Public workflow/catalog discovery remains anonymous. A killed registry atom disappears on the next load, including attempts to load its reference children. Instructions already present in a third-party chat cannot be recalled.

## Implementation decisions

- Reuse the existing explicit-copy handoff and clean external URLs. Context never travels in third-party URL parameters.
- Preserve OAuth key classification. Derive display attribution separately from the key name.
- Public catalog discovery remains anonymous; company tasks and private bodies require authentication and tenant authorization.
- Skills fetched over MCP are recorded with their body hash and registry version where available. Evidence comes from the durable event log, scoped to company, user, API key and session, over the last 24 hours, capped at 100 retrievals. Missing sessions, unavailable evidence and truncation are represented explicitly. This records retrieval, not proof that the model followed the instructions.
- Community instructions are opt-in and cannot grant authority to bypass existing write approval or accounting controls.
- The tools/list ceiling stays at 60,500 approximate tokens. Repeated list/load/briefing descriptions were shortened; no tool was demoted. Measured projections: gnubok 60,282; accounted 60,491.
- The deployed staging tier constraint already includes `product`. The migration adds `community` without replacing existing allowed tiers.
- Vendor acceptance tests are separate from implementation checks. Local development does not establish that every hosted AI client completes the workflow. ChatGPT/Grok runs are not a release gate for this implementation, per Emil's clarification.

## Fix from first principles

1. The gap is disconnected context: short prompts, client-specific plugin instructions and a read-only knowledge panel do not supply one consistent task and skill source to the app and MCP.
2. Reuse the existing handoff, onboarding connections, registry and pending operations. Keep one company/team skills table and one shared workflow source.
3. Contextual prompts plus server-fetched workflows serve existing AI clients with current knowledge. A separate AI prompt generator or automation engine would add cost and state without being needed for this plan.
