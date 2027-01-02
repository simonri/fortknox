// catalogueKnowledge of Accounted's src/lib/agent-skills/knowledge-list.ts; the knowledge folders' groups come with agent.web.08.
import type { KnowledgeOption } from "./types";

/**
 * The catalogue's knowledge list: the knowledge items the product ships.
 * What the community shared and what the company wrote itself are listed in
 * their own places, so they are left out here.
 *
 * One definition for the Kunskap kind of the catalogue, the agent picture's
 * Kunskap folders and the number on the picture's card, so the three agree.
 *
 * Pure and browser-safe.
 */
export function catalogueKnowledge<T extends { tier: KnowledgeOption["tier"] }>(
  options: readonly T[],
): T[] {
  return options.filter(
    (option) => option.tier !== "community" && option.tier !== "own",
  );
}
