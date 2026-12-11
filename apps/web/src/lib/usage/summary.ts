/**
 * Web copy of the wire shapes of Accounted's src/lib/usage/kinds.ts and src/lib/usage/summary.ts (billing.api.02),
 * copied by tenancy.web.08 for UsagePanel and UsageLimitDialog: what GET /billing/usage answers. The prices, the
 * counters and the summary itself are billing's, on the server.
 */

export const USAGE_KINDS = [
  "bank_payment",
  "peppol_send",
  "kivra_send",
  "billo_send",
  "signing",
  "bank_account",
  "ai_document",
] as const;

export type UsageKind = (typeof USAGE_KINDS)[number];

/** One kind's month for one company: what was used, what is included, and what that costs. */
export interface UsageLine {
  kind: UsageKind;
  used: number;
  /** What the month includes (for a kind included once, what earlier months left); null when the kind has no included amount. */
  included: number | null;
  /** Units above the included amount that carry a price; 0 for an unpriced or included kind. */
  billable: number;
  /** Null when not priced yet. */
  unit_price_ore: number | null;
  /** billable x unit_price_ore, whole öre. */
  amount_ore: number;
}

export interface CompanyUsageLine extends UsageLine {
  /** For a kind included once (signed documents), what the company's first units include in all; else null. */
  included_once: number | null;
  /** Whether the kind stops at the included amount and more can be asked for: it is billed, priced and gated. */
  offered: boolean;
  /** Whether an operator opened the charge for the company at today's price (consent.ts). */
  accepted: boolean;
  accepted_at: string | null;
  /** Whether units above the included amount are billed: offered, open, and someone pays (paying.ts). */
  billed: boolean;
}

export interface CompanyUsage {
  /** YYYY-MM in Stockholm time. */
  period: string;
  /** Whether someone pays for the company (its own subscription, or its byrå's agreement): without that, nothing above the included amount can be opened (paying.ts). */
  paying: boolean;
  /** Nobody pays yet, but the company's subscription, started during the trial, waits for its first charge (subscriptionStarting). */
  subscription_starting: boolean;
  lines: CompanyUsageLine[];
}
