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
