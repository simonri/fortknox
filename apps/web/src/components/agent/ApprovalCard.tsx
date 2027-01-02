import { PortStub } from "@/lib/port-stub";

/** Stub of Accounted's src/components/agent/ApprovalCard.tsx (agent.web.03), for AgentChat (agent.web.02). */
export default function ApprovalCard(_props: {
  operationId: string;
  operationNumber?: number | null;
  riskLevel: "low" | "medium" | "high";
  message: string;
  toolName?: string;
  operationType?: string;
  params?: Record<string, unknown>;
  preview?: unknown;
  periodStatus?: {
    period_id?: string | null;
    status: "open" | "locked" | "closed";
    lock_date?: string | null;
  };
  onRequestCorrection?: (correctionMessage: string) => void;
}): never {
  throw new PortStub("src/components/agent/ApprovalCard.tsx:default");
}
