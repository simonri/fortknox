# `api.common.invariants`

Port of Accounted's `src/lib/invariants/README.md`.

Shared **product contracts**: the formats and bounds that more than one consumer must agree on, with the reason for
each rule recorded next to it.

## What belongs here

A rule belongs here only when consumers **outside the owning module** need the identical invariant to validate input
or to generate compatible output.

The consumers are the web app, the public `/api/v1` surface, the MCP server, the SIE importer and exporter, and the
Skatteverket-bound generators (AGI, SRU, iXBRL). When two of those disagree about what a valid value looks
like, the disagreement is invisible until a customer's filing fails.

## What does not belong here

- **Rules specific to one module.** They stay in that module.
- **General helpers.** `api.common.utils`, `api.money`.
- **Database questions.** "Is this account in the company's chart?" is the bookkeeping module's account validation,
  not a format rule.
- **Business rules.** "Is this fiscal year open?" is a period question.

## Naming

The name must make the owning concept explicit: `is_account_number`, not `is_valid_number`. Two rules in here share
a byte-identical regex (`account_number` and `fiscal_year` are both `^\d{4}$`) and mean entirely different things;
the names are the only thing keeping a call site honest.

## Layout

| File | Owns |
|---|---|
| `org_number.py` | Swedish organisationsnummer / personnummer: the one 10-digit key, Luhn, whose number it is (legal or natural person), when two numbers are one, Skatteverket 12-digit conversion |
| `personal-number-shape.ts` | A personnummer or samordningsnummer where an organisationsnummer belongs: where it may be stored, where it is masked (parties owns it: `api.customers.personal_number_shape`) |
| `account_number.py` | BAS account number format (4 digits, always a string) |
| `iso_date.py` | `YYYY-MM-DD` shape, plus a real-calendar-date check |
| `fiscal_year.py` | Four-digit räkenskapsår key |
| `uuid.py` | UUID shape of every `id` column |
| `vat-number.ts` | EU VAT number format per member state (VIES prefix): the VIES pre-check and the readers of a seller's VAT number off a document (platform.api.10, not ported yet) |
| `zod.py` | Request-schema types built from the rules above, for API schemas |

`zod.py` is separate so that code which does not validate request bodies (the MCP server, report generators) can
import a rule without the schema machinery.

## Adding a rule

1. Write the rule and the **reason** in the docstring. A rule without a recorded reason gets re-litigated or worked
   around within a quarter.
2. Export a pure validator (primitives in, bool or `None` out).
3. Add the schema type to `zod.py` if an API surface needs it.
4. Replace the hand-rolled copies.
