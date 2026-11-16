import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/providers/PaletteProvider.tsx (import_export.web.05), mounted by the shell (web_shell.web.01): renders its
 * children until the owner ports it.
 */
export function PaletteProvider({
  children,
}: {
  children: ReactNode;
  nonce?: string;
}) {
  markPortStub("src/components/providers/PaletteProvider.tsx:PaletteProvider");
  return <>{children}</>;
}
