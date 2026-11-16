/**
 * Web copy of Accounted's src/lib/auth/bankid-flags.ts (auth; the API's port is api.auth.bankid.is_bankid_enabled),
 * for SecuritySettings (tenancy.web.05). The flag is the FORTKNOX_BANKID_ENABLED build variable (Accounted's
 * NEXT_PUBLIC_BANKID_ENABLED; flagEnabled's "on only for exactly 'true'").
 *
 * BankID is only available on the hosted deployment (requires TIC Identity
 * API). Self-hosted deployments never show the BankID option.
 */

import { isSelfHosted } from "@/lib/analytics/enabled";

export function isBankIdEnabled(): boolean {
  if (isSelfHosted()) return false;
  return import.meta.env.FORTKNOX_BANKID_ENABLED === "true";
}
