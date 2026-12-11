/**
 * Port of Accounted's src/lib/env/contract-revenue-switch.ts. FORTKNOX_CONTRACT_REVENUE_ENABLED (Accounted's
 * NEXT_PUBLIC_CONTRACT_REVENUE_ENABLED): pågående arbeten under K3 kapitel 23 (successiv vinstavräkning or the
 * färdigställandemetod): the page under bokslut, its routes, the uppdrag register and the year's booking. Unset = off
 * until the operator flips it. On only for exactly "true" (flagEnabled).
 */
export function contractRevenueEnabled(): boolean {
  return import.meta.env.FORTKNOX_CONTRACT_REVENUE_ENABLED === "true";
}
