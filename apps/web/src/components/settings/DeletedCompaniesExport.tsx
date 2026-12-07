"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/DeletedCompaniesExport.tsx
 * (tenancy.web.08, row in docs/port/manifest/stubs/tenancy.csv): deleted
 * companies whose archive can still be downloaded for 18 months (terms 9.3).
 * Renders nothing until GET /account/deleted-companies and its archive
 * download are served; the port would otherwise say "the list could not be
 * read" on every visit to the delete-account page.
 */
export function DeletedCompaniesExport() {
  markPortStub(
    "src/components/settings/DeletedCompaniesExport.tsx:DeletedCompaniesExport",
  );
  return null;
}
