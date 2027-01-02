import type { DashboardContext } from "@/lib/dashboard/context";
import { ENABLED_EXTENSION_IDS } from "@/lib/extensions/enabled-extensions";
import type { WikiCompany } from "./wiki-views";

/** The extension that is the agent connection: the MCP server. */
const AGENT_CONNECTION_EXTENSION = "mcp-server";

/**
 * What decides where an address of the wiki ends for a company: whether it
 * has the agent picture, whether Arkiv reads its documents, and whether the
 * installation has the agent connection. Read once here for /wiki and for
 * every page that forwards into it, so they ask wikiPlace about the same
 * company.
 *
 * `extensions` is what the installation is built with; a test names it.
 *
 * Port of Accounted's src/lib/agent-context/wiki-company.ts. It read the two switches (AGENT_PICTURE_COMPANY_IDS,
 * ARKIV_BRAIN_COMPANY_IDS) from the server's environment; the browser gets the same answers for the active company as
 * the menu's gates in GET /dashboard/context (api.web_shell.nav_rollouts).
 */
export function wikiCompany(
  context: DashboardContext,
  extensions: ReadonlySet<string> = ENABLED_EXTENSION_IDS,
): WikiCompany {
  const gate = context.shell === "company" ? context.navGate : null;
  return {
    picture: gate?.agentPictureEnabled === true,
    facts: gate?.arkivBrainEnabled === true,
    agentConnection: extensions.has(AGENT_CONNECTION_EXTENSION),
  };
}
