import { useQuery } from "@tanstack/react-query";
import { createFileRoute, Outlet } from "@tanstack/react-router";
import ChatSidebar from "@/components/agent/ChatSidebar";
import type { ConversationRow } from "@/components/agent/conversation-display";
import { DashboardLoading } from "@/components/shell/DashboardLoading";
import { CONNECT_AGENT_HREF, chatSwitchedOnFor } from "@/lib/agent/chat-switch";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { pageRead } from "@/lib/navigation/page-read";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * Two-pane chat layout: sidebar with conversations on the left, active
 * conversation (or empty state) in the main panel. Both /chat and /chat/$id
 * share this layout so the sidebar doesn't unmount on conversation switches.
 *
 * Port of Accounted's src/app/(dashboard)/chat/layout.tsx. The signed-out and no-company redirects are the `_app`
 * layout's, which renders no page then; the conversation list is GET /agent/conversations.
 */
export const Route = createFileRoute("/_app/chat")({
  component: ChatLayout,
});

function ChatLayout() {
  const context = useDashboardContext();

  const switchedOn = context ? chatSwitchedOnFor(context) : false;
  const built =
    context?.shell === "company" && context.agentIdentity.isVerified;
  const companyId = context?.companyId ?? null;

  const conversations = useQuery({
    ...pageRead<ConversationRow[]>("/agent/conversations?limit=100", companyId),
    enabled: switchedOn && built,
    // Read as the layout renders, and again on refresh: the list keeps its own changes in between.
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });

  // The chat is for a company whose assistant was built (agent_profiles
  // .verified_at). The build is removed, so a company without one has no chat
  // to open: it is led to Koppla en agent, where its own assistant connects.
  // Forwarding to Hem instead left a new account with no visible way to an
  // assistant at all (crm#1135).
  useReplaceRedirect(
    context && switchedOn && !built ? CONNECT_AGENT_HREF : null,
  );

  if (!context) return null;

  // The built-in assistant switched off for the company
  // (ASSISTANT_CHAT_ENABLED): /chat shows what took its place and every other
  // chat page leads there, built agent or not, and the conversation list is
  // never read.
  if (!switchedOn) return <Outlet />;

  if (!built) return null;
  if (conversations.isPending) return <DashboardLoading />;

  return (
    // MainContainer hands /chat a full-bleed h-full wrapper, so we don't
    // need negative margins to break out of any chrome padding.
    //
    // dvh handles mobile browser chrome shrinking on scroll. Mobile: subtract
    // the bottom nav (--bottom-nav-h, globals.css) so the chat pane fills the
    // visible viewport exactly. Desktop: fill the frame panel (<main> has an
    // explicit height there, so h-full resolves).
    <div className="flex h-[calc(100dvh-var(--bottom-nav-h))] md:h-full">
      <ChatSidebar
        initialConversations={conversations.data ?? NO_CONVERSATIONS}
        renderedAt={conversations.dataUpdatedAt || conversations.errorUpdatedAt}
      />
      <div className="flex-1 min-w-0 flex flex-col bg-background">
        <Outlet />
      </div>
    </div>
  );
}

/** A list that could not be read is an empty one, the same array on every render. */
const NO_CONVERSATIONS: ConversationRow[] = [];
