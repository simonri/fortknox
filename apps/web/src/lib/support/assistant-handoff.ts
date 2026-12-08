import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/support/assistant-handoff.ts (workspace.api.02) mergeIntoDraft: SupportLink
 * (web_shell.delta.02) merges the assistant's conversation into the form's draft when the assistant hands over to the
 * staff. Only the assistant's panel hands over, and it is off until the agent and workspace modules land, so the stub
 * throws. The workspace module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
export function mergeIntoDraft(
  _existing: string,
  _handoff: string,
  _formMax = 5000,
): string {
  throw new PortStub("src/lib/support/assistant-handoff.ts:mergeIntoDraft");
}
