import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/agent-context/wiki-views.ts (agent owns it, agent.api.16): the wiki's views and where
 * an address of the wiki ends for a company, for the old Assistenten settings page that only forwards into the wiki
 * (routes/_app/settings/assistant.tsx, tenancy.delta.01). The types are copied as the TS spells them (RULINGS 1).
 * Rows: docs/port/manifest/stubs/tenancy.csv.
 */

export const WIKI_VIEWS = [
  "context",
  "map",
  "facts",
  "memory",
  "skills",
] as const;
export type WikiView = (typeof WIKI_VIEWS)[number];

export interface WikiCompany {
  picture: boolean;
  facts: boolean;
  agentConnection?: boolean;
}

/** The address of a wiki view's place in the agent picture (a row of the picture, or Bokföringsregler for the profile). */
export function pictureHrefOfView(_view: WikiView): string {
  throw new PortStub("src/lib/agent-context/wiki-views.ts:pictureHrefOfView");
}

/** Where `href` ends for `company`: a /wiki address that /wiki would forward on, else `href` itself. */
export function wikiDestination(_href: string, _company: WikiCompany): string {
  throw new PortStub("src/lib/agent-context/wiki-views.ts:wikiDestination");
}
