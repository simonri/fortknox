import { createContext, type ReactNode, useContext } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/contexts/CompanyContext.tsx (tenancy.web.07). The dashboard shell (web_shell.web.01)
 * provides the company context on every page, so this stub must work rather than throw: it carries the value the
 * shell hands it, with the rows loosely typed until tenancy ports the context with the shared Company/Team types.
 */

export interface ByraTeamRef {
  id: string;
  name: string;
  role: "owner" | "admin" | "member";
  cockpitHref?: string;
}

export interface ForeignCompanyEntry {
  id: string;
  name: string;
  domain: string;
}

/** A companies row (types/index.ts Company) as the dashboard context carries it. */
export type CompanyRow = { id: string; name: string } & Record<string, unknown>;

export interface CompanyContextValue {
  company: CompanyRow | null;
  role: string | null;
  companies: { company: CompanyRow; role: string }[];
  isTeamMember: boolean;
  team: Record<string, unknown> | null;
  byraTeam?: ByraTeamRef | null;
  foreignCompanies?: ForeignCompanyEntry[];
  isSandbox: boolean;
  capabilities: string[];
  assistantAvailable: boolean;
  trialEndsAt: string | null;
  entitlementState: string;
  trialExpiredAt: string | null;
  lockedCompanyIds?: string[];
}

const CompanyContext = createContext<CompanyContextValue | null>(null);

export function CompanyProvider({
  children,
  value,
}: {
  children: ReactNode;
  value: CompanyContextValue;
}) {
  markPortStub("src/contexts/CompanyContext.tsx:CompanyProvider");
  return (
    <CompanyContext.Provider value={value}>{children}</CompanyContext.Provider>
  );
}

export function useCompany(): CompanyContextValue {
  const ctx = useContext(CompanyContext);
  if (!ctx) throw new Error("useCompany must be used within CompanyProvider");
  return ctx;
}

export function useCompanyOptional(): CompanyContextValue | null {
  return useContext(CompanyContext);
}

/**
 * useCapability as the TS wrote it, over the value the shell provides (the invoice inbox, integrations_core.web.04):
 * outside a provider it answers true. Non-throwing, like the provider.
 */
export function useCapability(key: string): boolean {
  markPortStub("src/contexts/CompanyContext.tsx:useCapability");
  const ctx = useContext(CompanyContext);
  if (!ctx) return true;
  return ctx.capabilities.includes(key);
}

/** useAssistantAvailable as the TS wrote it (the invoice inbox, integrations_core.web.04): true outside a provider. */
export function useAssistantAvailable(): boolean {
  markPortStub("src/contexts/CompanyContext.tsx:useAssistantAvailable");
  const ctx = useContext(CompanyContext);
  if (!ctx) return true;
  return ctx.assistantAvailable;
}
