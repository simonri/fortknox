# AGENTS.md: Fortknox

Swedish bookkeeping software: double-entry bookkeeping under Swedish accounting law (Bokföringslagen) for sole traders (enskild firma) and limited companies (aktiebolag). Multi-tenant: users belong to companies via `company_members`; `teams` group companies for consultants. Fortknox is a port of Accounted onto a Python/FastAPI and TanStack stack (`docs/port/PLAN.md`).

This file is the entry point for Codex and other agents that do not read `CLAUDE.md` on their own. It deliberately does not duplicate the project rules: Accounted's earlier copy drifted from its `CLAUDE.md` within weeks. Read `CLAUDE.md` first and follow it as written.

## Source of truth: `CLAUDE.md`

`CLAUDE.md` at the repo root holds everything that applies to every agent, and it wins whenever this file and it disagree:

- **Hard Rules**: the seven accounting invariants (the two sanctioned correction paths, storno and inline rättelse; engine-only journal writes; balanced entries; period locks; document retention; money math; account numbers as strings) and the general prohibitions (migrations, integrations-off core, dependencies, the wire identifiers that keep their gnubok names, diff scope, no em or en dashes).
- **When Uncertain**: stop and ask; Swedish domain questions go through the `swedish-*` skills, never training data.
- **Definition of Done**: every item, including last-mile verification in-session, and the three answers from **Fix From First Principles** in the PR body.
- **Commands**, **How work flows** (worktrees, `scripts/check.sh`, merging), **Architecture** (tenancy, MFA in `RequestContext`, event bus, crons, the MCP tools), **Testing**, and the **Decision Log** (`DECISIONS.md`).

Do not copy sections from `CLAUDE.md` into this file; link to them instead.

## Path-specific guidance (`.claude/rules/`)

The files below are the shared source of truth for path-specific guidance. Claude Code loads them through their `paths` frontmatter. Codex does not interpret that frontmatter, so before reading, editing, reviewing, or otherwise working with a matching path, read and follow the listed rule. Do not duplicate the rule bodies here.

- `.claude/rules/design.md`: points at `DESIGN.md`, the design system and locked tokens (`apps/web/src/**`, `packages/ui/src/**`)
- `.claude/rules/i18n.md`: sv/en conventions, "stays Swedish" surfaces
- `.claude/rules/api-routes.md`: `RequestContext` route pattern, endpoint map (`services/api/src/api/**/endpoints.py`)
- `.claude/rules/database.md`: migration rules, key tables/RPCs/triggers, integrity tests (`services/api/migrations/**`, `services/api/src/api/models/**`)
- `.claude/rules/mcp-server.md`: MCP tool authoring, staged-operation pattern, Auth0 connector auth (`services/api/src/api/mcp/**`, `packages/accounted-mcp/**`, `packages/gnubok-mcp/**`)
- `.claude/rules/bookkeeping.md`: BAS accounts, VAT treatments/rutor, core bookkeeping services
- `.claude/rules/legal-forms.md`: capability profiles, never `== "aktiebolag"` at call sites; contract in `docs/LEGAL-FORMS.md`
