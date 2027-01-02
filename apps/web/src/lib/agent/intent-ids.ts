/**
 * The ids of the intents a conversation can be started with, in the registry's order. Accounted's /chat/new asked the
 * server's registry (src/lib/agent/intents/registry.ts) whether the address names one; the registry and the intents'
 * prompts are the API's (api.agent.intents.registry), so the browser keeps their ids. intent-ids.test.ts reads the
 * Python registry and fails when the two differ.
 */
export const INTENT_IDS = [
  "general.help",
  "transaction.categorization",
  "inbox.bulk-book",
  "invoice.draft",
  "supplier_invoice.review",
  "vat.review",
  "bokslut.step",
  "verifikation.draft",
  "kpi.explain",
  "settings.help",
  "onboarding.empty",
] as const;

/** Whether the registry has an intent of that id. */
export function isIntentId(id: string): boolean {
  return (INTENT_IDS as readonly string[]).includes(id);
}
