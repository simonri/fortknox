import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dashboard/nav-row-claim.ts (reports.web.02): the sidebar-row claim the invoice
 * editor (invoicing.web.04) makes when it edits an offert at /invoices/new or /invoices/$id/edit, so DashboardNav
 * lights Offerter instead of Fakturor. Until reports ports it the claim is a no-op and the sidebar follows the URL;
 * nothing reads a claim yet (useNavRowClaim is DashboardNav's, ported with it). Row: docs/port/manifest/stubs/invoicing.csv.
 */
export function useClaimNavRow(_pathname: string, href: string | null): void {
  if (href)
    markPortStub("src/components/dashboard/nav-row-claim.ts:useClaimNavRow");
}
