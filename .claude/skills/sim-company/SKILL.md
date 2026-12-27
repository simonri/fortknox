---
name: sim-company
description: Prove a change on a simulated Swedish company with real books. An aktiebolag lives through 2024, 2025 and part of 2026 via the real MCP tools in a throwaway local database, and an answer key worked out from the same events judges moms, AGI, INK2 and the årsredovisning to the öre. Use when a change touches bookkeeping, reports, VAT, payroll, year-end or the årsredovisning, when you need a company with years of realistic data, or when a bug needs several months of books to show. Covers building it, reading a failure, and adding a case.
---

# The simulated company

**Not switched on yet.** The build plays its events through the MCP tools, and `api.mcp.service.execute_gnubok_tool` is a `PortStub` until mcp.api.04 lands: `sim-build` creates the company and stops at the first tool. Until then only the unit tests of the harness run (`src/api/tests/sim/test_*.py`). When that function no longer raises `PortStub`, the build runs: delete this paragraph.

`services/api/src/api/tests/sim/` holds one company and the arithmetic of what its books must say:

- `generate.py`: the company as facts. Seed in, events out, no database.
- `answer_key.py`: what the books must say, from those facts and Swedish rules. Imports no product code but `round_ore`.
- `build.py`: plays the events through the MCP tools, stage and approve, with the clock set to each event's day.
- `company.py`: `load_sim_company()`, the built company as a test reads it: its ids, its plan, its key and the tools.
- `judge/test_sim_*.py`: read the built company and compare it to the key. They never write.

It lives in a database of its own, `fortknox_sim`, on the local compose stack, never the dev database or prod. Everything but the seed is thrown away, and the same seed rebuilds the same company. Nothing leaves the machine: `network.py` answers Skatteverket's tax tables and VIES and refuses all else.

## Run it

From `services/api`, with `docker compose up -d` running:

```bash
uv run python -m api.cli closing sim-build --reset   # the small company, in a freshly migrated database
uv run task test_sim                                 # the judge: rerun as often as you like
uv run task test_sim -k arsredovisning
```

`test_sim` runs your code against the books already built, so a change to a report needs no rebuild. A change to anything that happens on a write, a booking or a stored file like the AGI XML, does: rerun `sim-build --reset`. So does a new migration. `sim-build --until 2024-06-30` stops partway through the company's life. `SIM_SCALE=full` is the big company: about 5,700 events. Tool logs land in `.local/sim/build.log`. A plain test run does not collect the judge: only `SIM_TESTS`, which `test_sim` sets, does.

To click around in the same company, build it into another migrated database on this machine for a user who exists there: set `SIM_POSTGRES_DB`, `SIM_USER_ID` and `SIM_PERSONNUMMER_KEY` (the `PERSONNUMMER_ENCRYPTION_KEY` its API runs with), see the top of `api/cli/closing/sim_build.py`. Use a database of your own, not the shared dev database.

## Read a failure

A failed test means the product and the key disagree. Neither is right by default.

1. Find the verifikat behind the number: `docker compose exec db psql -U fortknox fortknox_sim`, then `journal_entries` joined to `journal_entry_lines` by the `company_id` in `.local/sim/state.json`.
2. Decide from the law, not from the code: load the matching `swedish-*` skill.
3. The key is wrong: fix the key, and put the rule in the list at the top of `answer_key.py`.
4. The product is wrong: fix it, or if that is out of scope, leave a `pytest.mark.xfail(strict=True)` test that names the gap and say so in the pull request. It goes red the day the gap closes.

A build that stops prints the event and the tool's own refusal. A refusal is often the finding: a customer's agent would hit it too.

## Add a case

For a new report or feature, add a `judge/test_sim_<name>.py` that reads what the key already knows: take the company, key and state from `judge/readings.py`. When the company lacks the case (a dividend, a periodiseringsfond, a customer loss):

1. Add an event type in `generate.py`, and create it at a date a real company would.
2. Add what it posts in `answer_key.py`. Every event must balance, and the rule comes from the `swedish-*` skill, never from the product's code.
3. Add the tool calls in `build.py`.
4. Run `FORTKNOX_ENV=testing uv run python -m pytest src/api/tests/sim/test_answer_key.py`, then build and test.

The key must stay independent: if it imports the code it judges, it can only agree.

While the port runs, `generate.py` and `answer_key.py` are held to Accounted's by the golden parity test (`sim_company`): a new case waits until Accounted is no longer the reference.

Amounts in `generate.py` are whole kronor before moms, so moms stays exact and every rounding in the books is the product's. Fictional parties only, and personnummer stay samordningsnummer.
