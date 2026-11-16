"use client";

import { PortStub } from "@/lib/port-stub";
import type { BookingTemplateLibrary } from "@/types";

/**
 * Stub of Accounted's src/components/settings/TemplateForm.tsx (tenancy.web.06), with its props, for
 * BookDirectlyDialog's "Spara som mall" (integrations_core.web.03). Rendering it throws until tenancy ports it.
 */
export type TemplateFormMode = "create" | "edit" | "duplicate";

export function TemplateForm(_props: {
  mode: TemplateFormMode;
  initialTemplate?: BookingTemplateLibrary;
  entityLabels: Record<string, string>;
  duplicateNamePool?: string[];
  onSaved: () => void;
}): never {
  throw new PortStub("src/components/settings/TemplateForm.tsx:TemplateForm");
}
