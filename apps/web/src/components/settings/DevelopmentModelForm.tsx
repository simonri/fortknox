"use client";

import { markPortStub } from "@/lib/port-stub";

/**
 * Non-throwing stub of src/components/settings/DevelopmentModelForm.tsx (tenancy.web.08, row
 * in docs/port/manifest/stubs/tenancy.csv): the K3 punkt 18.7 model for internally generated intangibles. Renders nothing until
 * GET/PATCH /company/accounting-policies are served.
 */
export function DevelopmentModelForm() {
  markPortStub(
    "src/components/settings/DevelopmentModelForm.tsx:DevelopmentModelForm",
  );
  return null;
}
