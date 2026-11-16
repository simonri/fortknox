import { markPortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/support/draft.ts (workspace.api.01): the per-tab sessionStorage draft of the support
 * dialog, which SupportLink (web_shell.web.03) reads on open and writes while typing. Non-throwing: no stored draft,
 * and writes are dropped, so the typed text lives as long as the dialog does (Accounted's own behavior when storage
 * is unavailable). The workspace module replaces this file with the port and closes its row in stubs/web_shell.csv.
 */
const SOURCE = "src/lib/support/draft.ts";

export function readSupportDraft(): string {
  markPortStub(`${SOURCE}:readSupportDraft`);
  return "";
}

export function writeSupportDraft(_text: string): void {
  markPortStub(`${SOURCE}:writeSupportDraft`);
}

export function clearSupportDraft(): void {
  markPortStub(`${SOURCE}:clearSupportDraft`);
}
