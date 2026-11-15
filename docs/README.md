# Documentation

This directory explains how to understand, develop, operate and extend Fortknox. User and API documentation is served by the app itself (`/docs`, `llms.txt`), ported by the public_api module.

## Find your starting point

| I want to... | Start here |
| --- | --- |
| Run Fortknox locally | [README](../README.md#development) |
| Deploy or operate it | [Deployment and operator notes](DEPLOYMENT.md) |
| Understand the rules the code must keep | [CLAUDE.md](../CLAUDE.md) (hard rules 1-7) and [`.claude/rules/`](../.claude/rules/) |
| Follow or run the port from Accounted | [Port plan](port/PLAN.md) and [how the port runs](port/README.md) |
| Connect Claude | [README](../README.md#connect-claude-mcp) |

## Architecture and domain

- [Architecture](architecture.md): the engine, database enforcement, tenancy, integrations, MCP and events.
- [Glossary](glossary.md): white-label and byrå terms (brand, byrå team, home domain, signpost, cockpit).
- [Legal forms](LEGAL-FORMS.md): capability profiles and the cross-surface support contract.
- [Peppol foundation](PEPPOL_FOUNDATION.md): e-invoicing design and the Qvalia access-point facts.
- [Design system](../DESIGN.md): tokens, components and layout.
- [Swedish domain skills](../.claude/skills/): `swedish-*` accounting, tax, payroll and reporting knowledge, plus the industry and modifier packs.
- [White label](WHITELABEL.md): branding settings, identifiers that must not change, and custom brand domains.
- Legal-form research: [bostadsrättsförening](research/bostadsrattsforening-support-research.md), [ekonomisk förening](research/ekonomisk-forening-support-design.md).
- [Reference materials](reference/README.md): the K2 taxonomy package and annual-report example used by the iXBRL generator and its tests.
- [Community registry](../registry/README.md): registry entries and author profiles read by the community skills flow.
- [Skills v2](skills-v2-implementation.md): AI handoff, company and firm instructions, community skills decisions.

## Hosting and operations

- [Deployment and operator notes](DEPLOYMENT.md): the production compose project, what replaced Accounted's self-hosting kit, and vendor credential facts.
- [SIE import operations](operations/sie-import-backbone.md), [resumable provider registers](operations/provider-migration-jobs.md) and [Bokio supplier-invoice completion](plans/bokio-supplier-completion.md): runtime contracts, limits, flags and recovery.
- [Company migration reset](support/company-migration-reset.md): the support runbook for the archive-and-replace reset.
- [Switch-on checklist](port/PLAN.md#9-switch-on-checklist-the-users-part): what the user flips on.

## Security and policies

- [Company authorization policy](../.compliance/authorization-policy.md): membership and shared-resource decisions.
- [Privileged operations](security/authorization-policy.md): the actor, gate and retention contracts of the SIE and migration-reset operations.
- [Logging and observability](security/logging-and-observability.md): the redaction contract for anything sent to a third party.
- [Auth bot protection](security/auth-abuse-protection.md): the Turnstile rollout and rollback order.
- [Data classification and handling](../.compliance/Data_Classification_Handling.md), [DSAR runbook](../.compliance/dsar_runbook.md), [records of processing](../.compliance/ropa.yaml).
- [Compliance configuration](../.compliance/config.yml).

## Project history

- [Decision log](../DECISIONS.md): Fortknox decisions, with Accounted's log ([September and October 2026](decisions/accounted.md), [August 2026](decisions/accounted-2026-08.md)) kept verbatim.
- [Port decisions](port/DECISIONS.md) and [follow-ups](port/FOLLOWUPS.md): deviations from the plan and Accounted bugs ported as-is.

Agent contributors should start with [AGENTS.md](../AGENTS.md) and [CLAUDE.md](../CLAUDE.md). Keep setup commands in the hosting guides and architectural rules in their source documents; link to them instead of maintaining duplicate instructions.
