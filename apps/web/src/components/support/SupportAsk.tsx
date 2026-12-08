import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/support/SupportAsk.tsx (workspace.web.02): the AI assistant's panel in the
 * support dialog, which SupportLink loads lazily (web_shell.delta.02). The dialog shows it only where the company has
 * the support assistant, which GET /dashboard/context answers false until the agent module lands, so the stub renders
 * nothing. The workspace module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
interface SupportAskProps {
  companyId: string;
  ticketCount: number;
  onShowTickets: () => void;
  onWriteToSupport: () => void;
  onHandoff: (message: string) => void;
  onNavigate?: () => void;
}

export function SupportAsk(_props: SupportAskProps) {
  markPortStub("src/components/support/SupportAsk.tsx:SupportAsk");
  return null;
}
