import { createFileRoute } from "@tanstack/react-router";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { CHAT_REPLACED_HREF } from "@/lib/agent/chat-switch";
import { useReplaceRedirect } from "@/lib/navigation/redirect";

/**
 * /chat/intake started the interview that followed the assistant's build.
 * Both are gone; the address stays so an old link does not end in a 404, and
 * leads to /chat: the chat for a company that has it, and for every other
 * company the page that says what took its place.
 */
export const Route = createFileRoute("/_app/chat/intake")({
  component: ChatIntakePage,
  pendingComponent: ListPageSkeleton,
});

function ChatIntakePage() {
  useReplaceRedirect(CHAT_REPLACED_HREF);
  return null;
}
