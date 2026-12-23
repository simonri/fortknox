// Web copy of Accounted's src/lib/payments/orders/readiness.ts at f55bc8614 (banking.api.15): only the readiness values
// GET /payments/availability answers, copied by purchasing.delta.02; the rules come with banking.

export const PAYMENTS_READINESS = [
  "unavailable",
  "no_account",
  "ready",
  "verification_needed",
  "verification_pending",
  "verification_unknown",
] as const;

export type PaymentsReadiness = (typeof PAYMENTS_READINESS)[number];
