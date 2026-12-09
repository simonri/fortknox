# Decision Log

One line per decision, at most 300 characters: `[YYYY-MM-DD] <decision>: <why>`. Details belong in the PR body. Appended by agents and humans when a non-obvious choice is made. Read before re-litigating a past decision.

Keep the current calendar month here. Archive completed months verbatim under `docs/decisions/`, preserving their original order and wording.

Decisions about the port itself (dependencies, deviations from `docs/port/PLAN.md`) go in [docs/port/DECISIONS.md](docs/port/DECISIONS.md), not here.

- [Accounted, 2026-09-01 to 2026-10-03](docs/decisions/accounted.md): the log Fortknox inherited, kept verbatim. It explains why behavior the port preserves exists; its paths are Accounted's TypeScript layout.
- [Accounted, August 2026](docs/decisions/accounted-2026-08.md): Accounted's archived August month, kept verbatim (same caveats).
[2026-12-07] Test runs default to 4 xdist workers (FORTKNOX_TEST_WORKERS) and 3 concurrent runs (FORTKNOX_TEST_SLOTS); port_wave.js runs at most 5 agents at once: parallel port agents running 8-worker suites in up to 8 slots exhausted 32 GB RAM (kernel OOM kills, 2026-12-07).
[2026-12-09] CI runs the API suite as 3 shards x 2 builds (integrations, core-only) in parallel and without coverage: two full passes in a row took ~35 min per PR; coverage had no threshold and cost ~25%. `uv run task test` still reports coverage locally.
