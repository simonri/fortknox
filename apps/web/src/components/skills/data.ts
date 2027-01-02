import { catalogHref, type ItemKind } from "./hues";

/**
 * The addresses of Accounted's src/components/skills/data.ts: where an agent instruction's page is, by its id. The
 * file's reads (catalogue, usage, connections) and labels come with agent.web.05.
 */

/** The URL segment of an agent: its id, or own-<uuid> for an own agent (own/<uuid> in the API). */
export function agentSegment(agentId: string): string {
  return agentId.startsWith("own/") ? `own-${agentId.slice(4)}` : agentId;
}

/** The URL segments of the item pages that are not flows: a knowledge pack, or a shared community item. */
export function rulesSegment(atomId: string): string {
  return `kunskap.${atomId.replace("/", ".")}`;
}

/** Where a knowledge chip leads: an own knowledge item's page (egen.<id>), else the pack's. */
export function knowledgeHref(base: string, id: string): string {
  return id.startsWith("own/")
    ? `${base}/egen.${id.slice(4)}`
    : `${base}/${rulesSegment(id)}`;
}

/** Where an own item opens: a flow on the flow page (own-<id>), own knowledge and an own analysis on the item page (egen.<id>). */
export function ownItemHref(
  base: string,
  slug: string,
  kind: ItemKind,
): string {
  return kind === "workflow"
    ? `${base}/${agentSegment(slug)}`
    : knowledgeHref(base, slug);
}

/**
 * "Skriv själv": the new item's own page, empty, on the kind given. The kind
 * goes in ?typ= as the catalogue's addresses spell it (catalogHref), which
 * is what the page reads.
 */
export function createItemHref(base: string, kind: ItemKind): string {
  return catalogHref(`${base}/ny`, kind);
}
