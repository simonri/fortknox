"use client";

import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import { PortStub } from "@/lib/port-stub";
import type { BookingTemplateCategory, EntityType } from "@/types";

/**
 * Stub of Accounted's src/components/bookkeeping/TemplateApplyButton.tsx (bookkeeping.web.07), with its props, for
 * BookDirectlyDialog's "Använd mall" (integrations_core.web.03). Rendering it throws until bookkeeping ports it.
 */
interface Props {
  onApply: (
    lines: FormLine[],
    description: string,
    category?: BookingTemplateCategory,
  ) => void;
  entityType?: EntityType;
  /** The total the caller already knows (an underlag's amount); the person can still change it. */
  defaultAmount?: number;
  disabled?: boolean;
}

export default function TemplateApplyButton(_props: Props): never {
  throw new PortStub(
    "src/components/bookkeeping/TemplateApplyButton.tsx:default",
  );
}
