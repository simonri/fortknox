"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/import/UnderlagImportWizard.tsx (import_export.web.05)
 * for the import page (import_export.web.01), with its props. Rendering it throws until its chunk ports it.
 * Row: docs/port/manifest/stubs/import_export.csv.
 */
interface UnderlagImportWizardProps {
  onBack?: () => void;
}

export default function UnderlagImportWizard(
  _props: UnderlagImportWizardProps,
): never {
  throw new PortStub("src/components/import/UnderlagImportWizard.tsx:default");
}
