import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/RegisterImportButton.tsx (import_export.web.03), the "Importera" button
 * of the article, customer and supplier registers (parties.web.01): renders nothing until import_export ports it
 * (its /import wizard is not routed yet). Row: docs/port/manifest/stubs/parties.csv.
 */

/** src/lib/import/register-import-link.ts RegisterImportEntity, copied. */
export type RegisterImportEntity = "customers" | "suppliers" | "articles";

export function RegisterImportButton(_props: { entity: RegisterImportEntity }) {
  markPortStub(
    "src/components/import/RegisterImportButton.tsx:RegisterImportButton",
  );
  return null;
}
