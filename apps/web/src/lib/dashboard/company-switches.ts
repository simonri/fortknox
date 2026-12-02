import {
  type CompanyContextValue,
  useCompanyOptional,
} from "@/contexts/CompanyContext";
import { markPortStub } from "@/lib/port-stub";

/**
 * The CompanyProvider fields Accounted's dashboard layout added at the f55bc8614 pin, which GET /dashboard/context
 * already answers (api.web_shell.dashboard) but tenancy's CompanyContextValue does not name until tenancy.delta.06
 * brings src/contexts/CompanyContext.tsx to that pin.
 */
export interface ShellCompanyFields {
  /** The built-in chat for this company (ASSISTANT_CHAT_ENABLED, ASSISTANT_CHAT_COMPANY_IDS). */
  assistantChatEnabled?: boolean;
  /** The announced last day of the built-in chat, or null. */
  assistantChatUntil?: string | null;
  /** Where "Lägg till företag" leads for this user (components/settings/company-deletion.ts addCompanyHref). */
  addCompanyHref?: string;
  /** The AI assistant in the support dialog. */
  supportAssistant?: boolean;
  /** Manual booking on the booking screen (/bokfor) instead of the dialogs. */
  bookingScreen?: boolean;
  /** The send order on Utskick, for the listed users. */
  sendOrderSetup?: boolean;
}

export type ShellCompanyContextValue = CompanyContextValue & ShellCompanyFields;

function useShellContext(): ShellCompanyContextValue | null {
  return useCompanyOptional() as ShellCompanyContextValue | null;
}

/**
 * Stub of Accounted's src/contexts/CompanyContext.tsx useBookingScreenEnabled (tenancy.delta.06): whether manual
 * booking happens on the booking screen. Off outside a CompanyProvider.
 */
export function useBookingScreenEnabled(): boolean {
  markPortStub("src/contexts/CompanyContext.tsx:useBookingScreenEnabled");
  return useShellContext()?.bookingScreen === true;
}

/**
 * Stub of Accounted's src/contexts/CompanyContext.tsx useAssistantChatEnabled (tenancy.delta.06): the built-in chat
 * is on unless the context says it is switched off.
 */
export function useAssistantChatEnabled(): boolean {
  markPortStub("src/contexts/CompanyContext.tsx:useAssistantChatEnabled");
  return useShellContext()?.assistantChatEnabled !== false;
}
