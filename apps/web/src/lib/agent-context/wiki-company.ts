import { PortStub } from "@/lib/port-stub";
import type { WikiCompany } from "./wiki-views";

/**
 * Stub of Accounted's src/lib/agent-context/wiki-company.ts (agent owns it, agent.api.16): whether a company has the
 * agent picture (AGENT_PICTURE_COMPANY_IDS), Arkiv's facts, and the agent connection. Accounted read it on the
 * server from the environment, so agent's port answers it from the API (the dashboard context or a route of its
 * own) and the SPA reads it from there; this stub only names the shape. Row: docs/port/manifest/stubs/tenancy.csv.
 */
export function wikiCompany(
  _companyId: string | null | undefined,
): WikiCompany {
  throw new PortStub("src/lib/agent-context/wiki-company.ts:wikiCompany");
}
