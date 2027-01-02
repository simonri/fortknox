import { PortStub } from "@/lib/port-stub";
import type { ConversationRow } from "./conversation-display";

/** Stub of Accounted's src/components/agent/ChatSidebar.tsx (agent.web.03), for the /chat pages (agent.web.01). */
export default function ChatSidebar(_props: {
  initialConversations: ConversationRow[];
  /** When the list was read (epoch ms): the "now" its day groups and "5 min" labels count from at first. */
  renderedAt: number;
}): never {
  throw new PortStub("src/components/agent/ChatSidebar.tsx:default");
}
