/**
 * BankID feature flag (web copy of Accounted's src/lib/auth/bankid-flags.ts; the API's twin is
 * api.auth.bankid.is_bankid_enabled).
 *
 * BankID is only available on the hosted deployment (requires TIC Identity
 * API). Self-hosted deployments never show the BankID option.
 */

import { isSelfHosted } from "@/lib/analytics/enabled";

export function isBankIdEnabled(): boolean {
  if (isSelfHosted()) return false;
  // Accounted's flagEnabled: on only for exactly "true".
  return import.meta.env.FORTKNOX_BANKID_ENABLED === "true";
}
