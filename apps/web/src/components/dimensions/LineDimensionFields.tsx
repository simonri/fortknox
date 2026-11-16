"use client";

import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/dimensions/LineDimensionFields.tsx (ledger.web.01), with its props, for the
 * kostnadsställe/projekt pickers of the inbox booking dialogs (BookDirectlyDialog, BulkBookInboxDialog,
 * integrations_core.web.03). Rendering it throws until ledger ports it; both dialogs mount it only when
 * company_settings.dimensions_enabled.
 */
interface LineDimensionFieldsProps {
  /** Current dimensions map ({sie_dim_no: object_code}), a line's map or the header default. */
  dimensions: Record<string, string> | undefined;
  /** Fired per dimension; `code === null` clears the value. */
  onChange: (sieDimNo: string, code: string | null) => void;
  disabled?: boolean;
  /** Vertical layout for narrow containers (row popover); default is a 2-col grid. */
  stacked?: boolean;
  /** Extra classes merged into the combobox inputs (pass 'h-8' for dense contexts). */
  inputClassName?: string;
}

export default function LineDimensionFields(
  _props: LineDimensionFieldsProps,
): never {
  throw new PortStub(
    "src/components/dimensions/LineDimensionFields.tsx:default",
  );
}
