import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/FullArchiveDialog.tsx (import_export.web.03), the archive download the
 * settings migration-reset row (CompanyMigrationArchiveRow, tenancy.web.01) opens: renders nothing until the owner
 * ports it. Row: docs/port/manifest/stubs/tenancy.csv.
 */

type ArchiveMode = "active-company" | "migration-reset-source";

export function FullArchiveDialog(_props: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode?: ArchiveMode;
  companyId?: string;
}) {
  markPortStub("src/components/import/FullArchiveDialog.tsx:FullArchiveDialog");
  return null;
}
