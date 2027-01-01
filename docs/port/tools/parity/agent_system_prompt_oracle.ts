/**
 * Oracle for agent.api.04 (part 3): the assistant's system prompt, with the registry's rows in place of the database. The
 * glossary is given and ui-map.ts (which draws in the sidebar's components) replaced by an empty one, as the app's labels are
 * agent.api.16's. Recorded by record_agent_api04_part3.py.
 */
import { registerHooks } from "node:module";
import { resolve as path } from "node:path";
import { pathToFileURL } from "node:url";
import type { SupabaseClient } from "@supabase/supabase-js";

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
const source = () => import("@/lib/agent/chat/system-prompt");

type Args = Parameters<
  typeof import("@/lib/agent/chat/system-prompt").buildSystemPrompt
>[0];

// As the request carries it: a lone surrogate becomes U+FFFD.
const sent = (text: string) =>
  new TextDecoder("utf-8", { ignoreBOM: true }).decode(
    new TextEncoder().encode(text),
  );

// The product's name is the one text that differs.
const branded = (text: string) =>
  text
    .replace("av användaren i gnubok.", "av användaren i Fortknox.")
    .replace("den sida i Accounted där", "den sida i Fortknox där");

export const identity = async (args: Args, glossary: string[]) =>
  branded((await source()).buildIdentityBlock(args, glossary));

export const atoms = async (
  args: Args,
  registry: { id: string; is_active: boolean }[],
  profile: unknown,
) => {
  const from = () => {
    let rows = registry;
    const chain: Record<string, unknown> = {
      select: () => chain,
      eq: () => chain,
      is: () => chain,
      order: async () => ({ data: rows.filter((row) => row.is_active) }),
      in: async (_column: string, ids: string[]) => {
        rows = registry.filter((row) => ids.includes(row.id));
        return { data: rows };
      },
      maybeSingle: async () => ({ data: profile }),
    };
    return chain;
  };
  const prompt = await (await source()).buildSystemPrompt({
    ...args,
    supabase: { from } as unknown as SupabaseClient,
  });
  return {
    atomsLoaded: prompt.atomsLoaded,
    marks: prompt.blocks.map((block) => [block.type, block.cache_control]),
    skills: prompt.blocks.length > 1 ? sent(prompt.blocks[0].text) : null,
  };
};

export const flat = async (content: string) =>
  (await source()).flattenMemoryContent(content);
