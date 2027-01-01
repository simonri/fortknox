/**
 * Oracle for agent.api.05: the assistant's intents (what each is, and the first prompt it makes of what it captured), what is
 * captured without a database, and the TIC sections a partial refetch keeps. Recorded by record_agent_api05.py.
 *
 * ui-map.ts, which the intents reach through the system prompt's module, draws in the sidebar's components: an empty one
 * stands in for it.
 */
import { registerHooks } from "node:module";
import { resolve as path } from "node:path";
import { pathToFileURL } from "node:url";
import type { CaptureContext } from "@/lib/agent/intents/types";

registerHooks({
  resolve: (specifier, context, nextResolve) =>
    specifier.endsWith("/ask/ui-map")
      ? {
          url: pathToFileURL(path(__dirname, "agent_ui_map_stand_in.ts")).href,
          shortCircuit: true,
        }
      : nextResolve(specifier, context),
});

// Loaded on first use, after the hook is in place.
const intent = async (id: string) => {
  const { getIntent } = await import("@/lib/agent/intents/registry");
  const found = getIntent(id);
  if (!found) throw new Error(`no intent ${id}`);
  return found;
};

export const shape = async (id: string) => {
  const { buttonLabel, sheetTitle, atoms, tools, thinking } = await intent(id);
  return {
    buttonLabel,
    sheetTitle,
    atoms,
    tools,
    effort: thinking?.effort ?? null,
  };
};

// The product's name is the one text that differs.
export const prompt = async (
  id: string,
  captured: unknown,
  profileSummary: string | null,
) =>
  (await intent(id))
    .promptTemplate({ captured, profileSummary, activeMemory: [] })
    .replace("så fungerar det i Accounted", "så fungerar det i Fortknox");

/** `settings` is the company_settings row, the only one these captures read. */
export const capture = async (id: string, args: unknown, settings: unknown) => {
  const chain: Record<string, unknown> = {
    select: () => chain,
    eq: () => chain,
    maybeSingle: async () => ({ data: settings }),
  };
  const supabase = { from: () => chain };
  return (await intent(id)).capture(args, {
    supabase,
    userId: "u",
    companyId: "c",
  } as unknown as CaptureContext);
};

export const kept = async (
  fresh: Record<string, unknown>,
  previous: Record<string, unknown> | null,
) =>
  (await import("@/lib/agent/composer/tic-fetch")).keepLastKnownSections(
    fresh,
    previous,
  );
