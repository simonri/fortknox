import { PortStub } from "@/lib/port-stub";
import type { StoredStagedOperation } from "@/types";

/** Stub of Accounted's src/components/agent/ChatConversationView.tsx (agent.web.03), for the /chat pages (agent.web.01). */
export default function ChatConversationView(_props: {
  conversationId: string;
  intentId: string;
  contextRef: string | null;
  title: string;
  rawMessages: { role: string; content: unknown; hidden?: boolean }[];
  stagedOperations?: StoredStagedOperation[];
}): never {
  throw new PortStub("src/components/agent/ChatConversationView.tsx:default");
}
