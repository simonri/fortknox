import type { ModuleId } from "./manifest";

/**
 * Web copy of the CapabilitySurface type of Accounted's src/lib/modules/capabilities.ts, verbatim, which the
 * dashboard context's navGate carries. The resolution runs on the server (api.companies.modules.capabilities, read by
 * GET /dashboard/context).
 */
export interface CapabilitySurface {
  /**
   * Modules whose doors no surface shows: their package is switched off or
   * not in the company's country, or the module itself is not in the
   * country. The menu and MCP's tools/list both hide these. A winding_down
   * package stays (its open work must be reachable), and so does a package
   * outside the plan (the paywall answers at the door with how to get it).
   * Empty for every company without a stored profile or a package switch.
   */
  hidden: ModuleId[];
  /**
   * Modules the company's legal form does not offer: payroll for an enskild
   * firma that has not said it pays salaries (#782). The menu hides these,
   * as it always has; MCP lists their tools and refuses the writes at the
   * call, as it always has.
   */
  notForLegalForm: ModuleId[];
}
