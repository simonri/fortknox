# Fortknox

Swedish bookkeeping for small companies and the accounting firms (byråer) that serve them: the ledger, invoicing, bank sync, VAT, payroll, year-end and SIE, multi-tenant, with an MCP server so Claude can work in the books.

Fortknox is a port of Accounted (`erp-mafia/accounted`; gnubok / erp-base, Next.js and Supabase) onto a Python/FastAPI and TanStack stack. The port is in progress: [docs/port/PLAN.md](docs/port/PLAN.md) is the plan and [docs/port/README.md](docs/port/README.md) explains how it runs.

## Stack

- **API**: Python / FastAPI, PostgreSQL (pgvector), Redis
- **Workers**: Dramatiq background jobs with an APScheduler cron
- **Web**: TypeScript / TanStack Start SPA
- **Auth**: Auth0, with a dev mode for local work and tests

## Development

```bash
cd services/api && docker compose up -d     # Postgres 5442, Redis 6389, MinIO 9010/9011, Mailpit 1035/8035
cd services/api && uv sync && uv run task api
cd apps/web && pnpm install && pnpm dev     # http://127.0.0.1:3001
```

Copy `services/api/.env.example` to `services/api/.env` and `apps/web/.env.example` to `apps/web/.env`. With `FORTKNOX_AUTH_MODE=dev` in both, the web app signs in as `FORTKNOX_DEV_USER_EMAIL` without Auth0.

See [CLAUDE.md](CLAUDE.md) for the architecture, the commands and how work flows, [docs/README.md](docs/README.md) for the documentation index and [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for production.

## Connect Claude (MCP)

The API serves a remote MCP server at `/mcp`, signed in through Auth0 (dynamic client registration). Locally it is `http://localhost:8100/mcp` once `FORTKNOX_AUTH0_DOMAIN` is set; add it to Claude Code with `claude mcp add --transport http fortknox-local http://localhost:8100/mcp`, or try it in [MCP Inspector](https://github.com/modelcontextprotocol/inspector). The tools live in `services/api/src/api/mcp/`.

## License

[AGPL-3.0-or-later](LICENSE), like Accounted. See [NOTICE](NOTICE) for third-party attributions.

Accounted's copyright notice, which it carries in its README:

```text
gnubok - Swedish bookkeeping software
Copyright (C) 2025-2026 Jakob Wennberg

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
GNU Affero General Public License for more details.
```
