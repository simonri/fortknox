import type { BookingTemplate } from "@/lib/bookkeeping/booking-templates";
import { PortStub } from "@/lib/port-stub";
import type { BookingTemplateLibrary, EntityType } from "@/types";

/**
 * Stub of Accounted's src/components/transactions/TemplatePicker.tsx (banking.web.05), the template picker every
 * booking surface shares. TemplateBookDialog (bookkeeping.web.01) renders it when "Bokför från mall" opens, so the
 * dialog throws there until banking.web.05 lands. The props keep the original shape; `suggestedTemplates` is typed
 * loosely because its SuggestedTemplate type (src/lib/transactions/category-suggestions.ts) is banking's too.
 */
interface TemplatePickerProps {
  /** Which side of the catalog to show; 'all' for a form with no transaction (Ny verifikation). */
  direction: "expense" | "income" | "all";
  entityType?: EntityType;
  suggestedTemplates?: unknown[];
  onSelect: (template: BookingTemplate) => void;

  onSelectCounterparty?: (templateId: string) => void;
  onPickLibraryTemplate?: (raw: BookingTemplateLibrary) => void;
  onSelectAccount?: (accountNumber: string) => void;
  /** One line per template, colour dot, no cards (the picker sits beside the row). */
  dense?: boolean;
  selectedTemplateId?: string;
  includeSystemLibrary?: boolean;
}

export default function TemplatePicker(_props: TemplatePickerProps): never {
  throw new PortStub("src/components/transactions/TemplatePicker.tsx:default");
}
