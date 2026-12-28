"use client";

import type { TheaterModel } from "@/lib/import/theater-model";
import type { ImportPreview, ImportResult } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/ImportResultStep.tsx (import_export.web.03)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface ImportResultStepProps {
  result: ImportResult;
  onNewImport: () => void;
  onUndo?: (importId: string) => Promise<void> | void;
  /** When the theater ran, the reveal replaces the plain success header:
   *  the settled constellation beside the personalized story + the bank
   *  bridge. Absent (failure, oversized file, parse miss) = plain header. */
  preview?: ImportPreview | null;
  theaterModel?: TheaterModel | null;
}

export default function ImportResultStep(_props: ImportResultStepProps): never {
  throw new PortStub("src/components/import/ImportResultStep.tsx:default");
}
