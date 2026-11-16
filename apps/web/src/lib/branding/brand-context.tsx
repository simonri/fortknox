import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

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

/** The client-safe branding fields the auth pages read (Accounted's ClientBranding, src/lib/branding/public-brand.ts). */
export interface ClientBranding {
  appName: string;
  appUrl: string;
  authEmailFrom: string;
  logoUrl: string | null;
}

/**
 * Stub of Accounted's useBranding (tenancy.web.07), for the auth pages (auth.web.01): the default host's values,
 * which are api.companies.branding_config's platform defaults (DECISIONS 2026-11-15 tenancy.api.02), with app_url the
 * app's own URL (FORTKNOX_FRONTEND_URL, the API's FORTKNOX_FRONTEND_BASE_URL). tenancy replaces it with the per-host
 * brand merged over getBranding().
 */
export function useBranding(): ClientBranding {
  markPortStub("src/lib/branding/brand-context.tsx:useBranding");
  return {
    appName: "Fortknox",
    appUrl:
      import.meta.env.FORTKNOX_FRONTEND_URL ||
      (typeof window === "undefined" ? "" : window.location.origin),
    authEmailFrom: "noreply@fortknox.example",
    logoUrl: null,
  };
}
