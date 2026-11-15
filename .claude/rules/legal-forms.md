---
paths:
  - "services/api/src/api/tenancy/**"
  - "services/api/src/api/companies/**"
  - "services/api/src/api/teams/**"
  - "services/api/src/api/company_lookup/**"
  - "services/api/src/api/bookkeeping/**"
  - "services/api/src/api/reports/**"
  - "services/api/src/api/tax/**"
  - "services/api/src/api/deadlines/**"
  - "services/api/src/api/closing/**"
  - "services/api/src/api/annual_report/**"
  - "services/api/src/api/import_export/**"
  - "services/api/src/api/sie/**"
  - "services/api/src/api/migration_providers/**"
  - "services/api/src/api/backup/**"
  - "services/api/src/api/onboarding/**"
  - "apps/web/src/components/onboarding/**"
  - "apps/web/src/components/bookkeeping/year-end/**"
---

# Legal Forms

The contract is `docs/LEGAL-FORMS.md`. Read it before adding or branching on a legal form. The short version:

1. **Never compare `entity_type` to a string at a call site.** Read a capability from the form's profile (the tenancy module's port of Accounted's `lib/company/forms/**`, or the reader functions ported from `lib/company/entity-type.ts` until the profile lands): `resultClosingAccounts`, `ownerSettlementAccount`, `preparesArsredovisning`, `fiscalYearLockedToCalendar`, `usesPersonnummerAsOrgNumber`, `defaultAccountingMethod`, `simplifiedYearEndRegelverk` (snake_case in Python). If no capability expresses what you need, add one to the profile for every form; do not add a literal. Accounted's `literalLegalForm` ratchet (`scripts/checks/literal-legal-form.mjs`) is ported by the tooling module into `scripts/check.sh`.
2. **Never default a missing form** (`?? 'enskild_firma'`, `or "aktiebolag"`). Use the port of `resolveCompanyEntityType()`; a wrong form books to the wrong equity account.
3. **Tag data by capability** (`requires: 'employer'`, `requires: 'hasOwners'`), and by an array of form codes only when the law is about that specific form.
4. **Copy is form-neutral** ("företaget", "verksamheten"); words that differ by law come from the profile glossary. No new `_ef` / `_ab` message-key pairs.
5. **Account numbers for equity, result and settlement come from the profile**, never inline.

A form is supported only when it flows through every surface in the checklist in `docs/LEGAL-FORMS.md`. The creation flag stays until then.
