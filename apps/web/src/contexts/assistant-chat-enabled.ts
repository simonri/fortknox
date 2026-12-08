import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of useAssistantChatEnabled from Accounted's src/contexts/CompanyContext.tsx (tenancy.web.07, whose port is
 * apps/web/src/contexts/CompanyContext.tsx at the previous pin). Head reads the context's assistantChatEnabled,
 * which the Fortknox context does not carry yet; "on unless the layout said off" is then always on, so the stub
 * answers true and marks itself. tenancy brings CompanyContext.tsx to the pin, exports the hook from it and deletes
 * this file.
 *
 * Whether the built-in assistant chat is switched on (see
 * CompanyContextValue.assistantChatEnabled). Read it at every door that opens
 * the chat for a person, beside useAssistantAvailable where the door opens
 * the tool-loop runtime. On unless the layout said off, so also outside a
 * CompanyProvider: the server answers ASSISTANT_CHAT_OFF.
 */
export function useAssistantChatEnabled(): boolean {
  markPortStub("src/contexts/CompanyContext.tsx:useAssistantChatEnabled");
  return true;
}
