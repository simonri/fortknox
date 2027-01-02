import { createFileRoute } from "@tanstack/react-router";
import ChatNewStarter from "@/components/agent/ChatNewStarter";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { CHAT_INTENT_ID } from "@/lib/agent/ask/persist";
import { CHAT_REPLACED_HREF, chatSwitchedOnFor } from "@/lib/agent/chat-switch";
import { isIntentId } from "@/lib/agent/intent-ids";
import { useDashboardContext } from "@/lib/dashboard/use-dashboard-context";
import { useReplaceRedirect } from "@/lib/navigation/redirect";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/**
 * /chat/new: generic conversation bootstrap. Reads ?intent= and ?prompt=
 * from the URL and mounts AgentChat in fresh mode; AgentChat creates the
 * conversation server-side on first invoke and the client swaps the URL
 * to /chat/$id when the id streams back. The intent and seed are the
 * caller's, so suggestion chips and ⌘K can route here
 * inline instead of opening the slide-in sheet.
 */
export const Route = createFileRoute("/_app/chat/new")({
  component: ChatNewPage,
  pendingComponent: ListPageSkeleton,
});

function ChatNewPage() {
  const context = useDashboardContext();
  const query = useSearchParams();
  const switchedOn = context ? chatSwitchedOnFor(context) : false;
  // Switched off for the company (ASSISTANT_CHAT_ENABLED), no conversation
  // starts, whatever ?intent= says.
  useReplaceRedirect(context && !switchedOn ? CHAT_REPLACED_HREF : null);
  if (!context || !switchedOn) return null;

  const requested = onlyValue(query, "intent")?.trim() || CHAT_INTENT_ID;
  // Validate against the registry: a bogus ?intent= would otherwise render the
  // chat shell and then fail at invoke with a 400, which reads as "Anna is broken"
  // rather than "bad link". Fall back to general help instead.
  // Specialized intents run on the tool-loop runtime; where the deployment
  // cannot run it (#2204) the single-call console takes the same prompt as
  // general help instead of a chat that fails at invoke.
  const intent =
    isIntentId(requested) &&
    (requested === CHAT_INTENT_ID || context.assistantAvailable)
      ? requested
      : CHAT_INTENT_ID;

  return (
    <ChatNewStarter
      intentId={intent}
      seedUserMessage={onlyValue(query, "prompt") ?? ""}
    />
  );
}

/** A parameter given once. Repeated, it was an array on the server page, which read only strings. */
function onlyValue(query: URLSearchParams, name: string): string | undefined {
  const values = query.getAll(name);
  return values.length === 1 ? values[0] : undefined;
}
