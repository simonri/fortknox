import type { ExtensionNavItem } from "@/lib/dashboard/context";
import { markPortStub } from "@/lib/port-stub";

/** The props the dashboard layout passes (DashboardNav.tsx DashboardNavProps). */
export interface DashboardNavProps {
  companyName: string;
  entityType: string;
  paysSalaries?: boolean;
  dimensionsEnabled?: boolean;
  salesOrdersEnabled?: boolean;
  quotesEnabled?: boolean;
  hasWebshop?: boolean;
  hasMileage?: boolean;
  hasExpenseClaims?: boolean;
  arkivEnabled?: boolean;
  agentsEnabled?: boolean;
  isSandbox?: boolean;
  extensionNavItems?: ExtensionNavItem[];
  userName?: string | null;
  userEmail?: string | null;
}

/**
 * Stub of Accounted's src/components/dashboard/DashboardNav.tsx (reports.web.01), mounted by the dashboard shell (web_shell.web.01):
 * renders nothing until the owner ports it.
 */
export default function DashboardNav(_props: DashboardNavProps) {
  markPortStub("src/components/dashboard/DashboardNav.tsx:default");
  return null;
}
