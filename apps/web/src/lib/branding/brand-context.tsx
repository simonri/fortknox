import type { ReactNode } from "react";
import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/branding/brand-context.tsx (tenancy.web.07), mounted by the shell (web_shell.web.01): renders its
 * children until the owner ports it.
 */
export function BrandProvider({
  children,
}: {
  children: ReactNode;
  brand: unknown;
}) {
  markPortStub("src/lib/branding/brand-context.tsx:BrandProvider");
  return <>{children}</>;
}

/**
 * Stub of useBranding (tenancy.web.07), which InboxCustomDomainDialog (integrations_core.web.03) reads for the app
 * name. ClientBranding (src/lib/branding/public-brand.ts) is typed by that field.
 */
export function useBranding(): { appName: string } & Record<string, unknown> {
  throw new PortStub("src/lib/branding/brand-context.tsx:useBranding");
}
