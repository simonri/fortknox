import { useQuery } from "@tanstack/react-query";
import type { BolagetHubAccess } from "@/lib/bolaget/hub";
import { keepsShareRegister } from "@/lib/company/entity-type";
import type { CompanyDashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";

const CLOSED: BolagetHubAccess = {
  registers: false,
  money: false,
  agreements: false,
};

/**
 * Which halves of the Bolaget pages the active company has: the web twin of Accounted's src/lib/bolaget/gate.ts
 * bolagetHubAccess (and of bolagetGate, whose scopes 'registers' and 'all' are the first two halves), read from the
 * dashboard context's navGate, which carries the API's rollout switches. Null while the context loads; every half
 * closed without an active company. The API's own gate (api.corporate.gate) guards the data.
 */
export function useBolagetHubAccess(): BolagetHubAccess | null {
  const { data } = useQuery(dashboardContextQuery());
  if (!data) return null;
  const gate = (data as Partial<CompanyDashboardContext>).navGate;
  if (!gate) return CLOSED;
  const aktiebok = keepsShareRegister(gate.entityType);
  return {
    registers: aktiebok && gate.bolagetEnabled === true,
    money: aktiebok && gate.bolagetMoneyEnabled === true,
    agreements: gate.commitmentsEnabled === true,
  };
}
