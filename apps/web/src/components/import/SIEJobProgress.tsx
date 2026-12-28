"use client";

import type { ImportResult } from "@/lib/import/types";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/SIEJobProgress.tsx (import_export.web.04)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface SIEJobProgressProps {
  importId: string;
  onCompleted?: (result: ImportResult) => void;
  onUndone?: () => void;
}

export default function SIEJobProgress(_props: SIEJobProgressProps): never {
  throw new PortStub("src/components/import/SIEJobProgress.tsx:default");
}
