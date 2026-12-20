import type { AiClient } from "@/lib/onboarding/ai-clients";
import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/components/skills/run.ts (agent.web.05), for the Inkorg's "Hämta med Claude"
 * (FetchWithAiButton, documents.web.01). The types and pinCompany are the TS's; startInAi rejects with a PortStub
 * until agent ports the hand-off. Row: docs/port/manifest/stubs/documents.csv.
 */

/** Where a Claude start opens. */
export type ClaudeTarget = "web" | "desktop" | "cowork";

/** A start's prompt: bare for any address log, pinned (with the company) for the clipboard or a claude:// link. */
export interface StartPrompt {
  bare: string;
  pinned: string;
}

/** The prompt with the company pinned after it (see StartPrompt). */
export function pinCompany(prompt: string, pin: string): StartPrompt {
  return { bare: prompt, pinned: `${prompt} ${pin}` };
}

export type StartOutcome =
  | "prefilled"
  | "prefilled_copied"
  | "copied"
  | "copy_failed"
  | "no_app";

export async function startInAi(
  _client: AiClient,
  _target: ClaudeTarget,
  _prompt: StartPrompt,
  _fixedText: boolean,
): Promise<StartOutcome> {
  throw new PortStub("src/components/skills/run.ts:startInAi");
}
