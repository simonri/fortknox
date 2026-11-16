import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/agent-knowledge/AgentKnowledgePanel.tsx (agent.web.01), the "Vad din agent vet"
 * view of the assistant settings hub (AssistantSettingsContent, tenancy.web.01): renders nothing until the owner ports
 * it. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function AgentKnowledgePanel() {
  markPortStub(
    "src/components/agent-knowledge/AgentKnowledgePanel.tsx:AgentKnowledgePanel",
  );
  return null;
}
