import type { DashboardContext } from "@/lib/dashboard/context";

/**
 * What the built-in assistant's pages do about its switch
 * (ASSISTANT_CHAT_ENABLED and the companies that keep the chat), in one
 * place.
 *
 * For a company without the chat, /chat shows what took its place
 * (components/agent/ChatReplaced.tsx) and every other page of the assistant
 * leads there: a new conversation and a stored conversation. The addresses
 * of the removed interview (/chat/intake) and of the removed build
 * (/onboarding/agent) lead to /chat for every company. The chat layout asks,
 * and each chat page asks again: a layout is not rendered again when the
 * visitor moves between its pages.
 *
 * Port of Accounted's src/app/(dashboard)/chat/chat-switch.ts. The switch and today's Swedish date are read by the
 * API (assistant_chat_enabled_for in api.common.switches.assistant_chat_switch), which answers them for the active
 * company in GET /dashboard/context.
 */

/** Where a company without the chat is shown what took its place. */
export const CHAT_REPLACED_HREF = "/chat";

/**
 * Agenter > Koppla en agent: where the chat layout leads a company that has
 * the chat switched on but no built assistant (agent_profiles.verified_at).
 * The build is removed, so there is no chat for it to open; this is where its
 * own assistant connects.
 */
export const CONNECT_AGENT_HREF = "/settings/api";

/** Whether the active company has the built-in assistant today. On unless the API said off. */
export function chatSwitchedOnFor(context: DashboardContext): boolean {
  return context.companyContext.assistantChatEnabled !== false;
}
