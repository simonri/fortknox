/**
 * Oracle for the lib/api/schemas.ts port (platform.api.02): Zod's full issue list for a body, the key order of
 * each object schema, JS String#trim, the payment-link https check and the owner constants the schemas build on.
 * Recorded by record_platform_schemas.py; nothing here is Accounted code beyond the expressions it quotes.
 */

import * as schemas from "@/lib/api/schemas";
import { DIMENSION_RULE_POLICY } from "@/lib/bookkeeping/dimension-rule-policy";
import { ENTITY_TYPES } from "@/lib/company/entity-type";
import { PERSONAL_NUMBER_INPUT_RE } from "@/lib/customers/mask-personal-number";
import { DIMENSION_RULE_TYPES } from "@/lib/dimensions/rule-value";
import { MAX_INVOICE_EMAIL_COPY_RECIPIENTS } from "@/lib/invoices/email-recipients";
import { INVOICE_VAT_TREATMENT_OVERRIDES } from "@/lib/invoices/invoice-vat-override";
import { NON_IBAN_CURRENCIES } from "@/lib/invoices/payment-accounts";
import { INVOICE_POSTING_ACCOUNT_REGEX } from "@/lib/invoices/posting-account";
import { PERIOD_PLACEHOLDER_REQUIRES_START_MESSAGE } from "@/lib/invoices/recurring-placeholders";
import {
  ARTICLE_HOUSEWORK_TYPE_VALUES,
  DEDUCTION_LINE_ERRORS,
  DEDUCTION_TYPES,
  HUS_DEDUCTION_TYPES,
} from "@/lib/invoices/rot-rut-rules";
import { ACCOUNT_VAT_BOXES } from "@/lib/vat/account-vat-box";
import { ACCOUNT_VAT_TREATMENTS } from "@/lib/vat/account-vat-treatment";
import { COUNTRY_CONSISTENCY_MESSAGES } from "@/lib/vat/country-codes";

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
  };
}
