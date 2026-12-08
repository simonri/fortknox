import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/company/no-company-routes.ts isNoCompanyDashboardPath (tenancy.api.06), read by the
 * dashboard shell's route decisions (lib/dashboard/context.ts, web_shell.delta.01). Until tenancy ports it (with
 * the account-deletion page), it answers what the layout's own list said at the previous pin: Profil
 * (/settings/account) and below.
 */
export function isNoCompanyDashboardPath(pathname: string): boolean {
  markPortStub("src/lib/company/no-company-routes.ts:isNoCompanyDashboardPath");
  return pathname.startsWith("/settings/account");
}
