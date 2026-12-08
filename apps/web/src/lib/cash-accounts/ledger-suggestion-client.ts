import type { LedgerSuggestionView } from "@/lib/cash-accounts/ledger-suggestion-view";
import { markPortStub, PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/cash-accounts/ledger-suggestion-client.ts (banking.api.13), read by
 * useBankLedgerSuggestions (web_shell.web.06). A failed read is what the hook already handles (no suggestions, the
 * notice does not show), so fetchLedgerSuggestions rejects with the PortStub; onLedgerSuggestionsForgotten runs in an
 * effect and hands back a no-op unsubscribe, since nothing forgets answers before banking ports the client.
 */
export function fetchLedgerSuggestions(
  _companyId: string,
  _options: { connectionId?: string; fresh?: boolean } = {},
): Promise<LedgerSuggestionView[]> {
  return Promise.reject(
    new PortStub(
      "src/lib/cash-accounts/ledger-suggestion-client.ts:fetchLedgerSuggestions",
    ),
  );
}

/** Called whenever the answers were forgotten. Returns the unsubscribe. */
export function onLedgerSuggestionsForgotten(
  _listener: () => void,
): () => void {
  markPortStub(
    "src/lib/cash-accounts/ledger-suggestion-client.ts:onLedgerSuggestionsForgotten",
  );
  return () => {};
}
