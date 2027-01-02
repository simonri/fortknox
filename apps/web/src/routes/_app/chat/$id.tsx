import { queryOptions, useQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import ChatConversationView from "@/components/agent/ChatConversationView";
import { intentLabelKey } from "@/components/agent/intent-label-keys";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { CHAT_REPLACED_HREF, chatSwitchedOnFor } from "@/lib/agent/chat-switch";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { PAGE_READ } from "@/lib/navigation/app-router";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import type { StoredStagedOperation } from "@/types";

/**
 * /chat/$id: reads the conversation row + ordered messages, then hands them
 * to the client AgentChat so the user can continue typing against the
 * existing conversation_id. The agent loop on the server picks up via
 * /agent/invoke with conversation_id supplied.
 *
 * Port of Accounted's src/app/(dashboard)/chat/[id]/page.tsx. Its three reads are GET /agent/conversations/{id}, which
 * answers the person's own conversation in any of their companies: the page keeps to the active company. The signed-out
 * and no-company redirects are the `_app` layout's.
 */
export const Route = createFileRoute("/_app/chat/$id")({
  component: ChatConversationPage,
  pendingComponent: ListPageSkeleton,
});

interface StoredConversation {
  conversation: {
    company_id: string;
    intent_id: string;
    context_ref: string | null;
    title: string | null;
  };
  messages: { role: string; content: unknown; hidden?: boolean }[];
  /**
   * Proposals this thread staged that are still unanswered, so the approval
   * card comes back on resume rather than the proposal quietly waiting out
   * its expiry in Granskning with nothing here pointing at it.
   */
  staged_operations: StoredStagedOperation[];
}

/**
 * Null: no such conversation. Any other failure throws: an empty list would silently hide still-open proposals. The
 * view keeps the messages it started with, so an answer is never reused (gcTime 0) and only a refresh reads it again.
 */
function conversationQuery(id: string, companyId: string | null) {
  const path = `/agent/conversations/${encodeURIComponent(id)}`;
  return queryOptions({
    queryKey: [PAGE_READ, companyId, path],
    queryFn: async (): Promise<StoredConversation | null> => {
      const res = await apiFetch(path, { cache: "no-store" });
      if (res.status === 404) return null;
      if (!res.ok) throw new Error(`GET ${path} answered ${res.status}`);
      return ((await res.json()) as { data: StoredConversation }).data;
    },
    gcTime: 0,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

function ChatConversationPage() {
  const { id } = Route.useParams();
  const t = useTranslations("agent_chat");
  const context = useDashboardContext();
  const switchedOn = context ? chatSwitchedOnFor(context) : false;
  const companyId = context?.companyId ?? null;

  const { data, error } = useQuery({
    ...conversationQuery(id, companyId),
    enabled: switchedOn,
  });

  // The built-in assistant switched off for the company
  // (ASSISTANT_CHAT_ENABLED): no stored conversation is shown, whatever its
  // intent and whether or not the id exists, and nothing is read for it.
  useReplaceRedirect(context && !switchedOn ? CHAT_REPLACED_HREF : null);
  if (!context || !switchedOn) return null;

  if (error) throw error;
  if (data === undefined) return <ListPageSkeleton />;
  if (!data || data.conversation.company_id !== companyId) throw notFound();

  const { conversation, messages, staged_operations } = data;
  return (
    <ChatConversationView
      key={id}
      conversationId={id}
      intentId={conversation.intent_id}
      contextRef={conversation.context_ref}
      title={conversation.title ?? t(intentLabelKey(conversation.intent_id))}
      rawMessages={messages}
      stagedOperations={staged_operations}
    />
  );
}
