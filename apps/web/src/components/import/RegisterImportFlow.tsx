"use client";

import type { RegisterImportEntity } from "@/lib/import/register-import-link";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/RegisterImportFlow.tsx (import_export.web.06)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface RegisterImportFlowProps {
  entity: RegisterImportEntity;
  /** Back to the import choices: the rail's first crumb. */
  onBack?: () => void;
  /** The register picker, rendered under the rail. */
  entityPicker?: React.ReactNode;
}

export default function RegisterImportFlow(
  _props: RegisterImportFlowProps,
): never {
  throw new PortStub("src/components/import/RegisterImportFlow.tsx:default");
}
