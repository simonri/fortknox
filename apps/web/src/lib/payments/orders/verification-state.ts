/**
 * Web copy of the client-safe part of Accounted's src/lib/payments/orders/verification-state.ts (banking,
 * banking.api.17's row) at the pin, copied by tenancy.web.09 for the bank payments settings section and
 * VerificationStateText: the states and the sets the UI reads. deriveVerificationState and the link expiry are the
 * server's and stay with banking's port, which keeps this as its web copy. Row: docs/port/manifest/stubs/tenancy.csv.
 */

export const VERIFICATION_STATES = [
  "not_started",
  "form_open",
  "awaiting_signatory",
  "link_expired",
  "valid",
  "expiring",
  "expired",
] as const;

export type VerificationState = (typeof VERIFICATION_STATES)[number];

export type ProviderVerificationStatus = "valid" | "invalid" | "unknown";

/** States in which a form link is out and the provider may answer valid any moment: readers refresh. */
export const FORM_OUT_STATES: ReadonlySet<VerificationState> = new Set([
  "form_open",
  "awaiting_signatory",
]);

/** States the renewal nudge shows a worklist row for. */
export const RENEWAL_DUE_STATES: ReadonlySet<VerificationState> = new Set([
  "expiring",
  "expired",
]);

/** States in which a new form link is the way forward (the button says Verifiera, Förnya or Skapa ny länk). */
export const NEEDS_LINK_STATES: ReadonlySet<VerificationState> = new Set([
  "not_started",
  "link_expired",
  "expiring",
  "expired",
]);
