import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/import/import-failure.ts (import_export.api.07): the migration wizard
 * (ArcimMigrationWorkspace, integrations_core.web.02) turns a refused /import-sie response into its sentence. The
 * import_export module ports the file and keeps this shape.
 */
export interface ImportFailure {
  /** The Swedish sentence to show first. */
  message: string;
  /** The envelope's structured code or the legacy error tag, when any. */
  code: string | null;
  requestId: string | null;
  importId: string | null;
  /** Per-voucher, per-account or per-row lines the server attached. */
  details: string[];
}

export function describeImportResponseFailure(_input: {
  status?: number;
  body: unknown;
}): ImportFailure {
  throw new PortStub(
    "src/lib/import/import-failure.ts:describeImportResponseFailure",
  );
}

export function formatImportFailure(_failure: ImportFailure): string {
  throw new PortStub("src/lib/import/import-failure.ts:formatImportFailure");
}
