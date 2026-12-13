import { markPortStub } from "@/lib/port-stub";
import type { ClaudeTarget } from "./run";

/**
 * Stub of Accounted's src/components/skills/claude-target.ts (agent.web.05), for the Inkorg's "Hämta med Claude"
 * (FetchWithAiButton, documents.web.01). Non-throwing (it runs at render): the web, the one place every device can
 * open, with no remembered choice. Row: docs/port/manifest/stubs/documents.csv.
 */
const WEB_ONLY: readonly ClaudeTarget[] = ["web"];

function keep(_target: ClaudeTarget): void {}

export function useClaudeTarget(): [
  ClaudeTarget,
  (target: ClaudeTarget) => void,
  readonly ClaudeTarget[],
] {
  markPortStub("src/components/skills/claude-target.ts:useClaudeTarget");
  return ["web", keep, WEB_ONLY];
}
