import { markPortStub } from "@/lib/port-stub";
import type { RegisterImportEntity } from "./RegisterImportButton";

/**
 * Stub of Accounted's src/components/import/RegisterActionsMenu.tsx (import_export.web.06), the import/export menu
 * beside "Ny ..." of the article, customer and supplier registers: renders nothing until import_export ports it.
 * Row: docs/port/manifest/stubs/parties.csv.
 */
export function RegisterActionsMenu(_props: { entity: RegisterImportEntity }) {
  markPortStub(
    "src/components/import/RegisterActionsMenu.tsx:RegisterActionsMenu",
  );
  return null;
}
