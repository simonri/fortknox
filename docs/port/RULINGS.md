# Rulings

These rulings settle questions executors left open for "user confirmation". The user delegated execution of the
port (PLAN §7.1), so the orchestrator rules on engineering questions. A ruling is binding like PLAN.md. Only
changes to PLAN §1 decisions go back to the user.

## 2026-11-15: platform wave-0 exceptions (DECISIONS.md entries of 2026-11-15)

All approved as recorded. Close the rows they held open.

1. **Owner-module values as typed stubs.** Approved: constants, Literal aliases, schemas and exception classes that a
   later module owns, copied into the owner package because something must import them before that module lands.
   Examples: platform.api.02's 17 values, platform.api.04's bookkeeping and dimension error classes,
   platform.api.01's storage-proxy constants, platform.api.06's import_export classes whose constructors raise
   PortStub. Conditions, which already hold in the recorded cases:
   - Each is pinned to the TS by a parity test.
   - Each has a `stubs/<module>.csv` row that the owner closes.
   - Each is spelled once, in the owner package.

   This amends PLAN §4.10: a stub may be a value or a class, not only a raising function.
2. **Package conversions.** Approved: `api/idempotency/` and `api/rate_limit/` become packages, and
   `api.common.shared_types` / `api.common.skatteverket_types` follow the TypedDict/Literal convention with
   int/Decimal/float chosen per DB column type. Later modules import shared shapes from there.
3. **Structured-error registry.** Approved: it is generated from Node into `api/common/error_registry.py`, with
   user-visible prose rebranded to Fortknox. The `Accounted://` MCP resource URIs stay as wire identifiers (PLAN §1
   decision 2), and the MCP module keeps them.
4. **Early ports.** Approved: platform.api.05 and the user-facing.ts row may be ported early inside another chunk.
   Mark the early-ported rows done with `ported early by <chunk>`, and mark the chunk done when all its rows are closed.
5. **Prototype-key quirk.** Approved not to reproduce it in `get_error_entry`/`has_error_entry`: no registered code
   collides with a prototype key, and reproducing it would push a non-entry through the error path. Keep the
   FOLLOWUPS line. This is a narrow exception to PLAN §1 decision 1.
6. **structlog observability processor.** Approved for every structlog logger: redaction everywhere is the safer
   default for an accounting system.
7. **CSP origin mapping.** Approved: Supabase URL becomes `FORTKNOX_API_BASE_URL`, the WS URL becomes
   `FORTKNOX_CSP_WS_URL` (falling back to the API URL), and Turnstile becomes `FORTKNOX_TURNSTILE_SITE_KEY`. The
   `*.supabase.co` wildcards are removed in wave 7 (FOLLOWUPS).
8. **safe_fetch.** Approved: it refuses URLs that the WHATWG parser and httpx read differently. Stricter is correct
   for an SSRF guard.
9. **AI providers.** Approved: the shared chat-completions loop for the BYO openai-compatible provider, with the
   two recorded differences (max_steps+1 calls, `document.pdf` default filename).
10. **`idna` as a direct dependency.** Approved: it is already locked through httpx.

## 2026-11-16: platform wave-0, second round

11. **openai-compatible tool loop errors** (platform.api.01). When tool arguments can't be parsed, the text fed back to the model may use Python's json error wording; it does not need V8's SyntaxError wording. Arguments nested deeper than Python's recursion limit becoming invalid calls is accepted. The finish_reason gap is a real behavior difference and must be fixed: with AI_STRICT_JSON, `generate_structured` and `extract_from_document` must fail as the AI SDK did when finish_reason is not `stop` (NoOutputGeneratedError-equivalent), and when the text is not valid JSON (NoObjectGeneratedError-equivalent, same message), with tests.
12. **platform.api.02 owner values.** Ruling 1 approves the exception. Do not re-chunk. Close `src/lib/api/schemas.ts` and the chunk.
13. **Message-text fidelity, the general rule.** User-visible text (Swedish/English messages, error bodies, documents) must match Accounted exactly. Internal exception text that only reaches logs or a model's tool feedback may use the Python library's wording. A verifier may not hold a chunk open over it.
14. **Gates and stubs inside a wave.** A row blocked by a stub whose owner has not landed yet, including a later group of the same wave (e.g. auth after platform), is fine at the gate. The owner closes it.

## 2026-11-29: the Accounted pin

15. **Only the orchestrator moves the Accounted source.** Chunk, fix, gate and land agents never fetch, pull, merge or otherwise change the Accounted copy the manifest is generated from. That holds even when a user message asks to "pull" Accounted: that request is the orchestrator's, which re-pins between waves, never while agents run. An agent that sees such a request ports at the pin, says so in its result and moves on. Always pass `--accounted` with the pinned tree to `inventory.py` and `wave_args.py`; never rely on their default path.

## 2026-12-05: the founder exception, and nothing held back

16. **Accounted's founder exception is ported, and no Accounted feature waits for approval.** The user approved on
    2026-12-05: "yes port Accounted's founder-approved exception for removing an undone SIE import. assume we port
    everything." Migration 20261120140000 (support_remove_undone_sie_import and its branches in
    enforce_journal_entry_immutability, enforce_period_lock and retain_sie_batch_entry) is ported like any other
    Accounted feature (revision 0013_support_sie_removal, api.bookkeeping.support_sie_removal). "Assume we port
    everything" means no Accounted feature is held back for the user's approval in future: a re-pin marks no row
    `held`, and an upstream change to an enforcement trigger is ported (translate, don't improve) with an integrity
    test, never worked around.

## 2026-12-29: Fortknox is free, billing is not ported

17. **No subscription billing: everything is free for now.** The user decided on 2026-12-29 ("Ta bort följande: Abonemang -
    allt ska va gratis för nu"). This narrows ruling 16 for one module. Chunks billing.api.01, billing.api.02 and
    billing.web.01 are dropped: Stripe subscriptions, checkout, portal, webhook, trials, payment packs, usage metering and
    /settings/billing. billing.tests.01 and .02 stay: they test self-billing invoices, the building tax plan and RLS.
    - `FORTKNOX_EVERYTHING_FREE` (default true) entitles every company to every paid capability
      (api.companies.capabilities.is_everything_free). A module the company switched off stays off, and a self-host still
      needs its connector key. The test suite sets it to false so the ported gate stays tested.
    - api.billing.service is no stub: its usage gates refuse nothing, nobody pays, no Stripe customer exists. Call it as
      Accounted's code does; never add a quota, a price or a trial.
    - Every module ported from now on leaves out what only sells or limits the subscription: links to /settings/billing, trial
      countdowns, prices and payment terms in onboarding, terms, help and docs texts. Record each omission in DECISIONS.md.
    - Untouched: Stripe as the customers' own payment provider (webshops, invoice payment links), self-billing invoices,
      push_subscriptions, safety ceilings and the budgets that protect a provider's quota (TIC).

## Standing rule (applies to every module from now on)

There is no "awaiting user confirmation" state. When the plan doesn't settle a question, choose what best preserves
Accounted's behavior and fits PLAN.md. Then:

1. Record the choice in DECISIONS.md.
2. Close the row.
3. Move on.

An executor that disagrees with a ruling records why in DECISIONS.md and still follows it.
