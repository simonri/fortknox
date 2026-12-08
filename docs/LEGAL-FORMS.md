# Legal Forms: Capability Profiles

> Carried from Accounted's `docs/LEGAL-FORMS.md` (PLAN §5 dev_knowledge). The contract, its rationale, rules and non-goals are unchanged. Paths are rewritten to the Fortknox layout; where a sentence describes Accounted's state (counts, PR numbers), it is kept as history. The TypeScript contract below is the shape the tenancy module ports to Python (a frozen dataclass per form, snake_case fields); it is quoted as Accounted wrote it so the field names can be checked against the source.
>
> | Accounted | Fortknox |
> |---|---|
> | `src/lib/company/forms/**`, `src/lib/company/entity-type.ts` | the tenancy module's `services/api/src/api/companies/` (port of `lib/company/forms/**` and `lib/company/entity-type.ts`) |
> | `camelCase` reader functions (`resultClosingAccounts`, ...) | the same names in snake_case (`result_closing_accounts`, ...) |
> | `src/messages/*.json` | `apps/web/src/messages/{sv,en}.json` |
> | `src/lib/bookkeeping/bas-data` | the ledger module's BAS data in `services/api/src/api/accounts/` |
> | `<form>-entity-type.pg.test.ts` (pg-real) | a pytest per form in the tenancy module's tests (`services/api/src/api/tests/`), against real Postgres |
> | `scripts/checks/no-new-antipatterns.mjs` + `literal-legal-form.mjs`, `npm run check:guards` | `scripts/check.sh`, once the tooling module ports the guard (not there yet) |
> | `NEXT_PUBLIC_*` creation flag | a public web build-time variable (`FORTKNOX_*`, listed in `apps/web/vite.config.ts` `PUBLIC_ENV`) |
> | SQL `supported_entity_types()`, `seed_chart_of_accounts`, `correct_company_entity_type` | Python services (`db_objects.csv` disposition `python_service`): workspace, ledger and tenancy modules |

A legal form (`EntityType`: `enskild_firma`, `aktiebolag`, `ideell_forening`, `ekonomisk_forening`, `bostadsrattsforening`) changes what the ledger must do: which equity account a year closes to, whether an owner exists, which tax return is filed, which report exists. This document is the contract for how that variation is expressed in code so that the fourth and fifth form cost one file each, not another sweep of the codebase.

It applies to every change in the tenancy module's legal-form code (`services/api/src/api/companies/`) and to every site that today compares `entity_type` to a string. `.claude/rules/legal-forms.md` loads it for agents.

## The rule

Code asks what a company can do. It never asks which form it is.

A form is data: one profile object. A capability is the API: a named field on the profile. A call site that needs to know whether to show the INK2 page reads `profile.filings.income_return == "INK2"` (TS: `profile.filings.incomeReturn === 'INK2'`), never `entity_type == "aktiebolag"`. Adding a form is one profile file plus one line in `supported_entity_types()`, with zero call-site edits.

The contributor design for ekonomisk förening (Accounted PR #2652) reached the same conclusion and started it: `usesInk2`, `booksCurrentTax`, `supportsCorporateTaxDispositions`, `supportsAccountingFramework`, `requiresAuditorRegardlessOfSize`, `supportsMemberCapital`, and array-valued `entity_applicability`. Those become fields of the profile below; the functions stay as thin readers during the transition.

## The contract

```ts
// Accounted: src/lib/company/forms/types.ts
export interface LegalFormProfile {
  jurisdiction: 'SE'
  /** DB value and v1 API value. Never renamed. */
  code: EntityType
  /** Statutory Swedish name, shown as-is in both locales. */
  label: string
  /** NEXT_PUBLIC_* gate while the form is in beta; absent when open. */
  creationFlag?: string

  identity: { orgId: 'personnummer' | 'organisationsnummer' }
  fiscalYear: { calendarOnly: boolean }
  bookkeeping: {
    defaultMethod: 'cash' | 'accrual'
    /** Regelverk label for the 5 000 kr accrual threshold. */
    simplifiedRegelverk: 'K1' | 'K2'
    /** Which booking-template column the form reads: base (written for EF) or the `_ab` override. */
    templateColumn: 'base' | 'ab'
    /** Skattekonto ledger accounts, default first: 1630 for every form, 2012 also for EF. */
    skattekontoAccounts: readonly string[]
  }
  equity: {
    /** Account the year's result closes to, and the carry at next year start. */
    closing: string
    closingName: string
    priorYearCarry: string | null
    hasOwners: boolean
    /** Money settled with the owner or member: EF 2013/2018, AB 2893, förening 2890. */
    settlement: { withdrawal: string; contribution: string }
    /** Bound equity is member capital (2083/2084), not aktiekapital (ekonomisk förening). */
    memberCapital: boolean
  }
  filings: {
    /** The return the product prepares for the form; null when none is modelled (ideell: INK3 as an underlag, src/lib/reports/ink3). */
    incomeReturn: 'INK2' | 'NE' | 'INK3' | null
    booksCurrentTax: boolean
    corporateTaxDispositions: boolean
    arsredovisning: boolean
    frameworks: ReadonlyArray<'K1' | 'K2' | 'K3'>
    /** A Bolagsverket iXBRL taxonomy covers the form (K2 aktiebolag only today). */
    ixbrl: boolean
    /** A revisor is required whatever the size (EFL 8 kap. 1 §). */
    auditorAlwaysRequired: boolean
    /** The förenklat årsbokslut the product prepares, by its BFN allmänt råd; null when none (ideell förening: BFNAR 2010:1). */
    forenklatArsbokslut: 'BFNAR 2010:1' | null
    /** Where the revisorspåteckning comes from, as the PDF cites it (ABL 9 kap. 28 §, 8 kap. 32 § lagen om ekonomiska föreningar); null when no statute requires one. */
    revisorspateckningLagrum: string | null
  }
  /** Swedish words that differ by law. Everything else in copy stays form-neutral. */
  glossary: { entity: string; owner: string; meeting: string }
}
```

- The forms registry exports `LEGAL_FORMS`, a mapping from every `EntityType` to its `LegalFormProfile` (Accounted: `Record<EntityType, LegalFormProfile>` in `src/lib/company/forms/index.ts`). The mapping keeps exhaustiveness at the one place it belongs: profile construction. (Port note, not Accounted's text: Python has no compile-time equivalent, so the tenancy port needs a test that the mapping's keys equal `ENTITY_TYPES`.)
- The entity-type module keeps `ENTITY_TYPES`, `parse_entity_type`, `resolve_company_entity_type` and the flag helpers. Its fact functions (`result_closing_accounts`, `owner_settlement_account`, `prepares_arsredovisning`, `fiscal_year_locked_to_calendar`, `uses_personnummer_as_org_number`, `default_accounting_method`, `simplified_year_end_regelverk`, and the seven from #2652) become one-line readers of the profile and stay exported, so existing callers keep working.
- `by_entity_type` is not used outside the forms package.
- The registry is keyed by `(jurisdiction, code)` from the first day. `jurisdiction` is the literal type `'SE'` until a second country exists. No DB column, no API change, no migration now: the 2026-08-25 jurisdiction analysis owns that step.
- Every profile's account numbers must exist in the BAS data, and the closing and settlement accounts in the chart that `seed_chart_of_accounts` produces for that form. A unit test asserts the first, a real-Postgres test the second (the carry account is left to the engine's on-demand creation, as the AB seed does with 2098).
- A field every form answers the same way is a constant, not a capability, and a unit test refuses it. Fields for a form that is not shipped (member capital, a mandatory revisor) arrive with that form.

## Rules for the code around it

1. **No form names at call sites.** `entity_type == "…"`, `is_ef`, `is_ab`, and `or "enskild_firma"` defaults (TS: `?? 'enskild_firma'`) are replaced by a profile field as the file is touched. A file that needs a form name for a reason the profile cannot express (a Bolagsverket registry mapping, a migration, a test fixture) says why in a comment.
2. **Data is tagged by capability, form lists only when the law is form-specific.** A booking template, pack, report or deadline that applies to every employer says `requires: 'employer'`; one that needs an owner says `requires: 'hasOwners'`. A list of form codes is allowed only when the rule is genuinely about that form (an AB-only aktiekapital template), and it is an array, never a single string.
3. **Copy is form-neutral by default.** Write "företaget" and "verksamheten" where the law does not differ. Where it does, read the word from `profile.glossary`. No new `_ef` / `_ab` key pairs in `apps/web/src/messages/*.json`.
4. **Account numbers come from the profile or the chart data.** New code does not add inline BAS literals for equity, settlement or result accounts; it reads them from the profile. Other account literals follow the existing chart data path (the port of `getBASReference()`).
5. **SQL stays thin.** The three CHECK constraints keep validating through `supported_entity_types()`; a new form appends one value in one migration. The chart seed moves from a re-declared function to a `chart_seed_accounts(entity_type, …)` table read by one generic function when the next form is scheduled, so a form becomes an INSERT, not a seventh copy.
6. **Presentation may order forms.** The onboarding picker shows aktiebolag and enskild firma as the two primary cards and every other form under "Förening eller annan form", each marked creatable or coming soon from the registry. That is the only place a form name is a UI concern, and it is data-driven.

## Enforcement

The document does not enforce anything. These do:

- **Exhaustiveness** at `LEGAL_FORMS`: in Accounted a widened union did not compile until the profile existed (in Fortknox, see the port note on the registry above).
- **Ratchet `literalLegalForm`** (Accounted: `scripts/checks/literal-legal-form.mjs`, run by `scripts/checks/no-new-antipatterns.mjs`, baseline in `antipatterns-baseline.json`; Fortknox: to be ported by the tooling module into `scripts/check.sh`): counts form-code string literals in comparisons, ternaries, defaults and single-string tags in non-test application code (Accounted scanned `src/lib/`, `src/app/`, `src/components/`, `src/extensions/`; the tooling module sets the Fortknox scope when it ports the check into `scripts/check.sh`), excluding tests and the forms package. Baseline is the count at implementation time (69 comparisons in Accounted, tags counted separately). It may only go down. The check fails on an increase.
- **Ratchet `basAccountLiteral`** (Accounted: `scripts/checks/no-new-antipatterns.mjs`, patterns and territory in `scripts/checks/jurisdiction-welds.mjs`, per-file counts in `antipatterns-baseline.json`; Fortknox: to be ported by the tooling module into `scripts/check.sh`): quoted BAS account numbers and account-prefix checks (`account.startsWith('19')`, `/^19\d{2}$/`) in non-test application code, excluding `SE_PACK_TERRITORY` (the chart data, the `se-*` form profiles but not the registry beside them, year-end and the Swedish filings, kontrolluppgifter included: the future SE jurisdiction pack). Accounted's baseline at shipping (re-baselined on its main 2026-10-15): 1,525 sites in 242 files. A file's count may only go down and a new file may not introduce one; the check fails otherwise.
- **Real-Postgres test per form** (Accounted: `<form>-entity-type.pg.test.ts`): CHECK accepts the value, the three create services accept it, and the seeded chart contains the profile's equity accounts.
- **This rule file**: `.claude/rules/legal-forms.md` loads for agents touching the affected paths and points here. (Accounted deleted its `.claude/rules/` at f55bc8614 and dropped this bullet; Fortknox keeps the rule file.)

## What "supported" means

A form is not supported when onboarding accepts its label. It is supported when it flows through every surface below. The creation flag stays on until the list is green; a flag switched on with red items is a beta, and the picker says "beta".

API packages are under `services/api/src/api/`; web paths are under `apps/web/src/`. The owning port module is in parentheses.

| Surface | Where |
|---|---|
| Creation: lookup mapping, picker, BankID picker, `POST /api/v1/companies`, MCP `gnubok_create_company` | `company_lookup` (company_lookup), `components/onboarding` (onboarding), `companies` create-company service (tenancy) |
| Chart seed with the form's equity block and its typical income and cost accounts | `seed_chart_of_accounts` in `accounts` (ledger) |
| Booking templates, packs, category mapping, AI categorisation defaults | `bookkeeping` (bookkeeping: booking templates, packs), `agent` (agent: categorize) |
| Customer invoices, supplier invoices, expense claims (settlement account and wording) | `invoices` (invoicing), `expenses` (purchasing) |
| VAT: registration default, deadline schedule, non-registered booking | `vat` (vat), `tax`/`deadlines` deadline config (tax) |
| SIE import and export: equity accounts, opening-balance difference account, prior-year result | `sie`, `migration_providers` (import_export) |
| Payroll: allowed, personnel accounts, form-specific rules | `salary` (salary) |
| Year-end: closing account, carry, wizard steps, documents (årsredovisning; for ideell förening the förenklat årsbokslut, BFNAR 2010:1, Accounted #46) | `bookkeeping` year-end closing (bookkeeping), `closing` (closing; Accounted's `src/lib/bokslut/forenklat-arsbokslut`), `components/bookkeeping/year-end` (bookkeeping) |
| Filings: the right return is reachable, the wrong ones are hidden and refuse (ideell förening: the INK3 underlag, typed into Skatteverket's e-tjänst; no SRU file) | `reports` (reports; Accounted's `src/lib/reports` `ink2`, `ne-bilaga`, `ink3`), `tax` INK2/NE/SRU (tax), `annual_report` (closing) |
| Deadlines: at least the form's statutory set, no empty-list banner (the income return's deadline follows `filings.incomeReturn`) | `deadlines` deadline config (tax) |
| Reports and navigation | `reports` catalog (reports), `components/dashboard` (reports) |
| MCP tools, v1 API enums, agent skills and atoms say the same as the app | `mcp` (mcp), `public_v1` (public_api) |
| Copy in `sv` and `en`, help page, docs | `messages/{sv,en}.json` (web_shell), the `/help` route (public_api) |
| Change of form for a company created under the wrong one | the port of `correct_company_entity_type` and the posted-history path in `companies` (tenancy) |

## Non-goals

- Renaming DB or v1 API values (`aktiebolag` stays `aktiebolag`; no namespacing). This is also PLAN §1 decisions 2 and 3.
- Legal forms as extensions (in Fortknox: as integrations behind an `extension_data` flag). A form varies law that the kernel and the triggers must know at commit time; a form whose extension is off would book wrongly rather than fail. Extensions stay for connectors and verticals.
- A jurisdiction layer, SEK column renames, or changes to the `rutaNN` VAT contract. Those wait for a second country as the forcing function.
- Abstractions with one implementation. Every profile field must have at least two forms that answer it differently, or it is a constant and does not belong here.
