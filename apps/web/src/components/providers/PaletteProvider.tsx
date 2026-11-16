import type { ReactNode } from "react";
import { markPortStub } from "@/lib/port-stub";
import { DEFAULT_PALETTE, type Palette } from "@/lib/theme/palettes";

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

/**
 * Stub of Accounted's usePalette (same file), for AccountSettingsContent's palette row (tenancy.web.06). It must not
 * throw on that page's render path, so until the owner ports the provider it returns the default palette and a
 * setter that changes nothing (the picker keeps showing the default). Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function usePalette(): {
  palette: Palette;
  setPalette: (palette: Palette) => void;
} {
  markPortStub("src/components/providers/PaletteProvider.tsx:usePalette");
  return { palette: DEFAULT_PALETTE, setPalette: () => {} };
}
