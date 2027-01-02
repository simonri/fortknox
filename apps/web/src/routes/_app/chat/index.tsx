import { createFileRoute } from "@tanstack/react-router";
import ChatEmptyState from "@/components/agent/ChatEmptyState";
import { ChatReplaced } from "@/components/agent/ChatReplaced";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { chatSwitchedOnFor } from "@/lib/agent/chat-switch";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";

/**
 * Empty state for /chat. The sidebar (in the layout) shows the list; this
 * view appears when no specific conversation is selected. Offers an obvious
 * entry to start a fresh general.help conversation.
 *
 * A company without the chat (ASSISTANT_CHAT_ENABLED) is shown what took its
 * place instead: this is where the Chatt row in the menu and its other pages
 * lead.
 */
export const Route = createFileRoute("/_app/chat/")({
  component: ChatIndexPage,
  pendingComponent: ListPageSkeleton,
});

function ChatIndexPage() {
  const context = useDashboardContext();
  if (!context) return null;
  if (!chatSwitchedOnFor(context)) {
    return (
      <ChatReplaced until={context.companyContext.assistantChatUntil ?? null} />
    );
  }
  return <ChatEmptyState />;
}
