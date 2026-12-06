/**
 * Oracle for the lib/api/schemas.ts port (platform.api.02, brought to the f55bc8614 pin by platform.delta.03): Zod's full issue list for a body, the key order of
 * each object schema, JS String#trim, the payment-link https check and the owner constants the schemas build on.
 * Recorded by record_platform_schemas.py; nothing here is Accounted code beyond the expressions it quotes.
 */

import * as schemas from "@/lib/api/schemas";
import { CUSTOMER_RECEIVABLE_DESCRIPTION_MAX } from "@/lib/bookkeeping/customer-receivable-lines";
import { DIMENSION_RULE_POLICY } from "@/lib/bookkeeping/dimension-rule-policy";
import { CUSTOMER_ADVANCE_ACCOUNT } from "@/lib/bookkeeping/overpayment";
import { PAYMENT_FEE_ACCOUNT } from "@/lib/bookkeeping/payment-fee";
import {
  MAX_PAYOUT_FEES,
  PAYOUT_FEE_DESCRIPTION_MAX,
} from "@/lib/bookkeeping/payout-fee-lines";
import {
  ARTICLE_HOUSEWORK_TYPE_VALUES,
  DEDUCTION_LINE_ERRORS,
  DEDUCTION_TYPES,
  HUS_DEDUCTION_TYPES,
} from "@/lib/bookkeeping/rot-rut-rules";
import { SUPPLIER_DEBT_DESCRIPTION_MAX } from "@/lib/bookkeeping/supplier-debt-lines";
import {
  VOUCHER_LINE_VAT_KINDS,
  VOUCHER_LINE_VAT_RATES,
} from "@/lib/bookkeeping/voucher-line-vat-code";
import { VOUCHER_WARNING_CODES } from "@/lib/bookkeeping/voucher-plausibility";
import {
  CARD_LEDGER_PATTERN,
  CARD_LEDGER_RANGE_TEXT,
  CASH_OR_CARD_LEDGER_PATTERN,
} from "@/lib/cash-accounts/card-ledger";
import { NON_IBAN_CURRENCIES } from "@/lib/cash-accounts/invoice-payment-accounts";
import { PURCHASE_CATEGORY_CODES } from "@/lib/categories/purchase-categories";
import { ENTITY_TYPES } from "@/lib/company/entity-type";
import { PERSONAL_NUMBER_INPUT_RE } from "@/lib/customers/mask-personal-number";
import { DIMENSION_RULE_TYPES } from "@/lib/dimensions/rule-value";
import { EXPENSE_CLAIM_REVERSE_CHARGE_KINDS } from "@/lib/expenses/expense-claim-vat";
import { ARTICLE_MATCH_MAX_ROWS } from "@/lib/import/articles/types";
import { MAX_INBOX_ITEMS_PER_REMOVAL } from "@/lib/inkorg/remove-items";
import {
  INVOICE_COLOR_PATTERN,
  INVOICE_FOOTER_TEXT_MAX_LENGTH,
  INVOICE_HEADER_TEXT_MAX_LENGTH,
} from "@/lib/invoices/branding-constants";
import { MAX_INVOICE_EMAIL_COPY_RECIPIENTS } from "@/lib/invoices/email-recipients";
import { INVOICE_VAT_TREATMENT_OVERRIDES } from "@/lib/invoices/invoice-vat-override";
import { LINE_QUANTITY_MESSAGES } from "@/lib/invoices/line-quantity";
import { INVOICE_POSTING_ACCOUNT_REGEX } from "@/lib/invoices/posting-account";
import { PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE } from "@/lib/invoices/recurring-placeholders";
import { SEND_ORDER_WAYS } from "@/lib/invoices/send-order";
import { MILEAGE_COUNTER_ACCOUNTS } from "@/lib/mileage/counter-accounts";
import { ORE_ROUNDING_ACCOUNT } from "@/lib/money";
import {
  NORDEA_AGREEMENT_ID_PATTERN,
  NORDEA_SIGNER_ID_PATTERN,
} from "@/lib/payments/nordea";
import {
  SWEDBANK_CORPORATE_PAY_ID_PATTERN,
  SWEDBANK_ISO1_AGREEMENT_PATTERN,
  SWEDBANK_SIGNER_ID_PATTERN,
} from "@/lib/payments/swedbank";
import { PERSON_REJECTION_CATEGORIES } from "@/lib/pending-operations/rejection-categories";
import {
  BULK_IDS_MAX,
  SHARED_ACKNOWLEDGMENT_GROUPS,
} from "@/lib/pending-operations/shared-acknowledgment";
import { MAX_BANK_ROW_SPLIT } from "@/lib/reconciliation/limits";
import { BEHANDLINGSHISTORIK_CATEGORIES } from "@/lib/reports/behandlingshistorik-types";
import { VAT_DECLARATION_CHECK_CODES } from "@/lib/reports/vat-declaration-checks";
import { VACATION_DAYS_MINIMUM } from "@/lib/salary/employee-update-rules";
import {
  EXTRA_TAX_AMOUNT_MAX,
  EXTRA_TAX_AMOUNT_RANGE,
  EXTRA_TAX_PERCENTAGE_RANGE,
} from "@/lib/salary/extra-tax";
import {
  FORA_FOK_ID_FORMAT,
  FORA_FOK_ID_PATTERN,
} from "@/lib/salary/fora/markup";
import { RECURRING_LINE_ITEM_TYPES } from "@/lib/salary/recurring-lines";
import { ACCOUNT_VAT_BOXES } from "@/lib/vat/account-vat-box";
import { ACCOUNT_VAT_TREATMENTS } from "@/lib/vat/account-vat-treatment";
import { COUNTRY_CONSISTENCY_MESSAGES } from "@/lib/vat/country-codes";
import { CARD_ISSUERS, SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS } from "@/types";

type AnySchema = {
  safeParse: (v: unknown) => {
    success: boolean;
    data?: unknown;
    error?: { issues: unknown[] };
  };
};

/** `schemas[name].safeParse(JSON.parse(body))`: success, the parsed data as JSON text (key order kept) and every
 * issue in Zod's order. */
export function zodIssues(name: string, body: string): unknown {
  const schema = (schemas as Record<string, unknown>)[name] as AnySchema;
  const result = schema.safeParse(JSON.parse(body));
  if (result.success)
    return {
      success: true,
      data: JSON.stringify(result.data ?? null),
      issues: [],
    };
  const issues = (
    result.error!.issues as {
      code: string;
      path: (string | number)[];
      message: string;
    }[]
  ).map((i) => ({
    code: i.code,
    path: i.path.map((p) => (typeof p === "number" ? p : String(p))),
    message: i.message,
  }));
  return { success: false, data: null, issues };
}

function shapeOf(schema: unknown): Record<string, unknown> | null {
  let s = schema as
    | {
        _zod?: { def?: Record<string, unknown> };
        shape?: Record<string, unknown>;
      }
    | undefined;
  for (let i = 0; i < 6 && s; i++) {
    if (s.shape && typeof s.shape === "object") return s.shape;
    const def = s._zod?.def;
    if (!def) return null;
    s = (def.in ?? def.innerType ?? def.schema) as typeof s;
  }
  return null;
}

/** Object.keys(shape) of every exported object schema (through .refine/.transform/.pipe wrappers). */
export function shapeKeys(): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const [name, value] of Object.entries(schemas)) {
    const shape = shapeOf(value);
    if (shape) out[name] = Object.keys(shape);
  }
  return out;
}

/** String.prototype.trim. */
export function jsTrim(s: string): string {
  return s.trim();
}

/** The payment_link_url refine of lib/api/schemas.ts, as written there. */
export function httpsUrl(v: string): boolean {
  try {
    return new URL(v).protocol === "https:";
  } catch {
    return false;
  }
}

/** Zod 4's z.string().url() check: `new URL(v)` must not throw (protocol and hostname unrestricted). */
export function zodUrl(v: string): boolean {
  try {
    new URL(v.trim());
    return true;
  } catch {
    return false;
  }
}

/** The values the port copied from their owner modules (DimensionsBagSchema, a schema, is pinned by zodIssues). */
export function ownerConstants(): unknown {
  return {
    ENTITY_TYPES: [...ENTITY_TYPES],
    ACCOUNT_VAT_TREATMENTS: [...ACCOUNT_VAT_TREATMENTS],
    ACCOUNT_VAT_BOXES: [...ACCOUNT_VAT_BOXES],
    COUNTRY_CONSISTENCY_MESSAGES,
    // run.mjs sorts object keys, and this one's order matters: entries keep it.
    DIMENSION_RULE_POLICY: Object.entries(DIMENSION_RULE_POLICY),
    DIMENSION_RULE_TYPES: [...DIMENSION_RULE_TYPES],
    MAX_INVOICE_EMAIL_COPY_RECIPIENTS,
    INVOICE_POSTING_ACCOUNT_REGEX: INVOICE_POSTING_ACCOUNT_REGEX.source,
    INVOICE_VAT_TREATMENT_OVERRIDES: [...INVOICE_VAT_TREATMENT_OVERRIDES],
    DEDUCTION_TYPES: [...DEDUCTION_TYPES],
    HUS_DEDUCTION_TYPES: [...HUS_DEDUCTION_TYPES],
    ARTICLE_HOUSEWORK_TYPE_VALUES: [...ARTICLE_HOUSEWORK_TYPE_VALUES],
    DEDUCTION_LINE_ERRORS,
    NON_IBAN_CURRENCIES: [...NON_IBAN_CURRENCIES],
    PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE,
    PERSONAL_NUMBER_INPUT_RE: PERSONAL_NUMBER_INPUT_RE.source,
    // The f55bc8614 pin's owner values.
    PURCHASE_CATEGORY_CODES: [...PURCHASE_CATEGORY_CODES],
    MILEAGE_COUNTER_ACCOUNTS: [...MILEAGE_COUNTER_ACCOUNTS],
    SWEDBANK_CORPORATE_PAY_ID_PATTERN: SWEDBANK_CORPORATE_PAY_ID_PATTERN.source,
    SWEDBANK_ISO1_AGREEMENT_PATTERN: SWEDBANK_ISO1_AGREEMENT_PATTERN.source,
    SWEDBANK_SIGNER_ID_PATTERN: SWEDBANK_SIGNER_ID_PATTERN.source,
    NORDEA_AGREEMENT_ID_PATTERN: NORDEA_AGREEMENT_ID_PATTERN.source,
    NORDEA_SIGNER_ID_PATTERN: NORDEA_SIGNER_ID_PATTERN.source,
    VAT_DECLARATION_CHECK_CODES: [...VAT_DECLARATION_CHECK_CODES],
    BEHANDLINGSHISTORIK_CATEGORIES: [...BEHANDLINGSHISTORIK_CATEGORIES],
    PERSON_REJECTION_CATEGORIES: [...PERSON_REJECTION_CATEGORIES],
    BULK_IDS_MAX,
    SHARED_ACKNOWLEDGMENT_GROUPS: [...SHARED_ACKNOWLEDGMENT_GROUPS],
    MAX_INBOX_ITEMS_PER_REMOVAL,
    CARD_LEDGER_PATTERN: CARD_LEDGER_PATTERN.source,
    CARD_LEDGER_RANGE_TEXT,
    CASH_OR_CARD_LEDGER_PATTERN: CASH_OR_CARD_LEDGER_PATTERN.source,
    CARD_ISSUERS: [...CARD_ISSUERS],
    CUSTOMER_ADVANCE_ACCOUNT,
    PAYMENT_FEE_ACCOUNT,
    MAX_PAYOUT_FEES,
    PAYOUT_FEE_DESCRIPTION_MAX,
    SUPPLIER_DEBT_DESCRIPTION_MAX,
    CUSTOMER_RECEIVABLE_DESCRIPTION_MAX,
    ORE_ROUNDING_ACCOUNT,
    VOUCHER_WARNING_CODES: [...VOUCHER_WARNING_CODES],
    INVOICE_COLOR_PATTERN: INVOICE_COLOR_PATTERN.source,
    INVOICE_FOOTER_TEXT_MAX_LENGTH,
    INVOICE_HEADER_TEXT_MAX_LENGTH,
    FORA_FOK_ID_FORMAT,
    FORA_FOK_ID_PATTERN: FORA_FOK_ID_PATTERN.source,
    EXTRA_TAX_AMOUNT_MAX,
    EXTRA_TAX_AMOUNT_RANGE,
    EXTRA_TAX_PERCENTAGE_RANGE,
    VACATION_DAYS_MINIMUM,
    RECURRING_LINE_ITEM_TYPES: [...RECURRING_LINE_ITEM_TYPES],
    EXPENSE_CLAIM_REVERSE_CHARGE_KINDS: [...EXPENSE_CLAIM_REVERSE_CHARGE_KINDS],
    VOUCHER_LINE_VAT_KINDS: [...VOUCHER_LINE_VAT_KINDS],
    VOUCHER_LINE_VAT_RATES: [...VOUCHER_LINE_VAT_RATES],
    MAX_BANK_ROW_SPLIT,
    SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS: [
      ...SUPPLIER_INVOICE_REVERSE_CHARGE_KINDS,
    ],
    ARTICLE_MATCH_MAX_ROWS,
    LINE_QUANTITY_MESSAGES,
    SEND_ORDER_WAYS: [...SEND_ORDER_WAYS],
  };
}

// ── Near-valid bodies ───────────────────────────────────────────────────────────────────────────────────────

type Issue = {
  code: string;
  path: PropertyKey[];
  message: string;
  expected?: string;
  values?: unknown[];
  origin?: string;
  minimum?: number | bigint;
  maximum?: number | bigint;
  inclusive?: boolean;
};

const UUID = "8b7a9f3e-1d2c-4b5a-9e8f-7d6c5b4a3e2d";
// Values that pass a common check of the TS schemas (formats, account numbers, codes, dates in the past).
const STRINGS = [
  "Test",
  UUID,
  "2025-01-15",
  "2025-01-01",
  "2025-01-31",
  "1930",
  "3001",
  "SEK",
  "a@b.se",
  "https://example.com",
  "x",
  "199001011234",
  "5566778899",
  "556677-8899",
  "SE556677889901",
  "12:00",
  "2025-01",
  "2025",
  "rot",
  "manual",
  "monthly",
  "NDEASESS",
  "SE4550000000058398257466",
  "1234-5678",
  "12345",
  "Test AB",
  "1",
  "0",
  "A",
]; // prettier-ignore
const NUMBERS = [1, 100, 0, 2025, 12, 25, 1930, 0.5];

function candidates(issue: Issue, current: unknown): unknown[] {
  if (issue.code === "invalid_value" && issue.values) return issue.values;
  if (issue.code === "invalid_type") {
    switch (issue.expected) {
      case "string":
        return STRINGS;
      case "number":
      case "int":
        return NUMBERS;
      case "boolean":
        return [true, false];
      case "object":
      case "record":
        return [{}];
      case "array":
        return [[], [{}], [{}, {}], [UUID], ["Test"]];
    }
  }
  if (issue.code === "too_small" && typeof issue.minimum === "number") {
    const min = issue.minimum;
    if (issue.origin === "string") return ["x".repeat(min), "1".repeat(min)];
    if (issue.origin === "array")
      return [
        Array.from({ length: min }, () =>
          Array.isArray(current) && current.length ? current[0] : {},
        ),
      ];
    return [issue.inclusive ? min : min + 1, Math.ceil(min) + 1, ...NUMBERS];
  }
  if (issue.code === "too_big" && typeof issue.maximum === "number") {
    const max = issue.maximum;
    if (issue.origin === "string")
      return [typeof current === "string" ? current.slice(0, max) : "x"];
    if (issue.origin === "array")
      return [Array.isArray(current) ? current.slice(0, max) : []];
    return [issue.inclusive ? max : max - 1, 1, 0];
  }
  return [...STRINGS, ...NUMBERS, true, false, [], [{}], {}, null];
}

function getAt(body: unknown, path: PropertyKey[]): unknown {
  let cur = body as Record<PropertyKey, unknown> | undefined;
  for (const p of path)
    cur = cur && typeof cur === "object" ? (cur[p] as typeof cur) : undefined;
  return cur;
}

function setAt(body: unknown, path: PropertyKey[], value: unknown): unknown {
  if (!path.length) return value;
  const [head, ...rest] = path;
  const base: Record<PropertyKey, unknown> =
    body && typeof body === "object"
      ? Array.isArray(body)
        ? ([...body] as unknown as Record<PropertyKey, unknown>)
        : { ...(body as Record<PropertyKey, unknown>) }
      : typeof head === "number"
        ? ([] as unknown as Record<PropertyKey, unknown>)
        : {};
  base[head] = setAt(base[head], rest, value);
  return base;
}

function issuesOf(schema: AnySchema, body: unknown): Issue[] {
  const r = schema.safeParse(JSON.parse(JSON.stringify(body)));
  return r.success ? [] : (r.error!.issues as Issue[]);
}

/** A body `schemas[name]` accepts (or the closest one found), by greedy repair from `{}`: fix the first issue the
 * schema reports that some candidate value reduces, with the candidate that leaves the fewest issues; then give
 * each object key it left out the first candidate the schema still accepts. Returns {body, success}, the body as
 * JSON text so its key order survives. `seed` (JSON text) is where the repair starts. Deterministic: no randomness, no clock beyond the schemas' own. */
function under(prefix: PropertyKey[]): (issue: Issue) => boolean {
  return (issue) =>
    issue.path.length > prefix.length &&
    prefix.every((p, i) => issue.path[i] === p);
}

/** Greedy repair of the issues `only` selects. A candidate object or array is first repaired inside itself
 * (`depth` levels), so `[{}]` for a required line array counts with its lines' fields filled. */
function repair(
  schema: AnySchema,
  start: unknown,
  only: (issue: Issue) => boolean,
  depth: number,
): { body: unknown; issues: Issue[] } {
  let body = start;
  let issues = issuesOf(schema, body);
  for (let step = 0; step < 80; step++) {
    const open = issues.filter(only);
    if (!open.length) break;
    let improved = false;
    for (const issue of open) {
      // An object-level issue ("give at least one field"): try each key the body lacks.
      const shape = issue.path.length ? null : shapeOf(schema);
      const tries: [PropertyKey[], unknown][] = [];
      if (shape) {
        for (const key of Object.keys(shape))
          if (body && typeof body === "object" && !(key in body))
            for (const c of candidates(
              { code: "custom", path: [], message: "" },
              undefined,
            ))
              tries.push([[key], c]);
      } else if (issue.path.length) {
        for (const c of candidates(issue, getAt(body, issue.path)))
          tries.push([issue.path, c]);
      }
      let best: { body: unknown; issues: Issue[] } | null = null;
      for (const [path, c] of tries) {
        let next = setAt(body, path, c);
        let found = issuesOf(schema, next);
        if (depth > 0 && c && typeof c === "object")
          ({ body: next, issues: found } = repair(
            schema,
            next,
            under(path),
            depth - 1,
          ));
        // Progress: fewer issues, or as many with this issue gone (a value that satisfies it and trips another).
        const gone = !found.some(
          (f) =>
            f.message === issue.message &&
            f.path.join("\u0000") === issue.path.join("\u0000"),
        );
        const better =
          found.length < issues.length ||
          (found.length === issues.length && gone && path === issue.path);
        if (better && (!best || found.length < best.issues.length))
          best = { body: next, issues: found };
      }
      if (best) {
        ({ body, issues } = best);
        improved = true;
        break;
      }
    }
    if (!improved) break;
  }
  return { body, issues };
}

export function nearValid(name: string, seed = "{}"): unknown {
  const schema = (schemas as Record<string, unknown>)[name] as AnySchema;
  let { body, issues } = repair(schema, JSON.parse(seed), () => true, 3);
  const shape = shapeOf(schema);
  if (
    !issues.length &&
    shape &&
    body &&
    typeof body === "object" &&
    !Array.isArray(body)
  ) {
    for (const key of Object.keys(shape)) {
      if (key in (body as object)) continue;
      for (const c of [...STRINGS, ...NUMBERS, true, false, [{}], {}, []]) {
        const next = setAt(body, [key], c);
        if (!issuesOf(schema, next).length) {
          body = next;
          break;
        }
      }
    }
  }
  return { body: JSON.stringify(body), success: !issues.length };
}
