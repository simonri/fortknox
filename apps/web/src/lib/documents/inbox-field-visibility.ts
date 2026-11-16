import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/documents/inbox-field-visibility.ts selectInboxFields (documents.api.02), which picks
 * the extracted fields the invoice inbox shows (InvoiceInboxWorkspace, integrations_core.web.04).
 */
export interface VisibleField {
  key: string;
  label: string;
}

export function selectInboxFields<T extends VisibleField>(_opts: {
  documentKind: string | null | undefined;
  fields: readonly T[];
  hasValue: (key: string) => boolean;
  showAll: boolean;
}): { shown: T[]; hiddenCount: number } {
  throw new PortStub(
    "src/lib/documents/inbox-field-visibility.ts:selectInboxFields",
  );
}
