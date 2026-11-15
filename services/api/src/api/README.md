# Application source

The FastAPI application and its supporting modules live here, in the `api` package. Import application code with absolute `api.` imports.

| Directory | Purpose |
| --- | --- |
| `<module>/` | One package per domain module: `endpoints.py` (routes), `service.py` (business logic), `repository.py` (queries), `schemas.py` (pydantic models) |
| `bookkeeping/` | Accounting engine; the only writer of journal tables |
| `auth/`, `users/` | Auth0 JWT verification, dev auth, and the user model |
| `models/` | SQLAlchemy models, one file per table group |
| `mcp/` | MCP server and the `gnubok_*` tools |
| `worker/` | Dramatiq actors and the APScheduler cron table |
| `common/` | Shared utilities: database helpers, repositories, pagination, uploads, file storage |
| `tests/` | pytest suites per module, shared fixtures, and parity fixtures |

`app.py` builds the FastAPI app, `api.py` includes the module routers, and `settings.py` reads `FORTKNOX_*` environment variables. Tests live in `tests/<module>/` and run against real Postgres.

Run the server, worker, tests, and generators from `services/api` or the repository root. Configuration, migrations (`services/api/migrations`), and setup scripts remain outside this package. See [CLAUDE.md](../../../../CLAUDE.md) for the hard rules and development workflow, and [docs/port/PLAN.md](../../../../docs/port/PLAN.md) for module boundaries.
