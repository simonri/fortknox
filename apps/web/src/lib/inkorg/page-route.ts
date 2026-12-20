/**
 * What Accounted's /inkorg server page (src/app/(dashboard)/inkorg/page.tsx, documents.web.01) did with the rule of
 * lib/inkorg/inbox-page.ts, for the web route. Fortknox: the rule and its reads stay on the server (GET /inkorg/page,
 * services/api/src/api/documents/inkorg_endpoints.py); the route turns its answer into the page's outcome here.
 */
import type { InkorgStartable } from "./decision";
import { LEGACY_INBOX_HREF } from "./flag";

/** Why a company's inbox is the workspace and not the new page (lib/inkorg/inbox-page.ts). */
export type NotNewInboxReason =
  | "outside_rollout"
  | "no_extension"
  | "sandbox_lock"
  | "no_capability";

/** GET /inkorg/page's data. */
export interface InkorgPageAnswer {
  why: NotNewInboxReason | null;
  startable: {
    supplier_invoices: boolean;
    expenses: boolean;
    sole_trader: boolean;
    cash_method: boolean;
  } | null;
  owner_account: string | null;
}

/**
 * No company is no rollout: Accounted's page sent a request without a company to the workspace. GET /inkorg/page
 * answers COMPANY_CONTEXT_MISSING then, which the route reads as this answer.
 */
export const NO_COMPANY_ANSWER: InkorgPageAnswer = Object.freeze({
  why: "outside_rollout",
  startable: null,
  owner_account: null,
});

/** GET /inkorg/page's answer from its response: the data, the no-company answer, or a thrown failed read. */
export async function readInkorgPageAnswer(
  res: Response,
): Promise<InkorgPageAnswer> {
  const json = (await res.json().catch(() => null)) as {
    data?: InkorgPageAnswer;
    error?: { code?: unknown };
  } | null;
  if (res.ok && json?.data) return json.data;
  if (json?.error?.code === "COMPANY_CONTEXT_MISSING") return NO_COMPANY_ANSWER;
  throw new Error(`GET /inkorg/page answered ${res.status}`);
}

export type InkorgRouteOutcome =
  | { kind: "not_found" }
  | { kind: "redirect"; href: string }
  | { kind: "page"; startable: InkorgStartable; ownerAccount: string | null };

/**
 * Without the invoice-inbox extension neither page exists: not found. For every other company whose inbox is not
 * the new page the route sends it to the workspace, which owns the paywall and the sandbox lock.
 */
export function inkorgRouteOutcome(
  answer: InkorgPageAnswer,
): InkorgRouteOutcome {
  if (answer.why === "no_extension") return { kind: "not_found" };
  if (answer.why !== null || !answer.startable)
    return { kind: "redirect", href: LEGACY_INBOX_HREF };
  return {
    kind: "page",
    startable: {
      supplierInvoices: answer.startable.supplier_invoices,
      expenses: answer.startable.expenses,
      soleTrader: answer.startable.sole_trader,
      cashMethod: answer.startable.cash_method,
    },
    ownerAccount: answer.owner_account,
  };
}
