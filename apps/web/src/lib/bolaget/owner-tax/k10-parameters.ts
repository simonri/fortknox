// Port of Accounted's src/lib/bolaget/owner-tax/k10-parameters.ts: supportedK10Years. Web copy of the years only; the figures stay in services/api's api/corporate/owner_tax/k10_parameters.py, and a test keeps the two in step.

/** The inkomstår whose K10 figures are published. */
const YEARS = [2026];

export function supportedK10Years(): number[] {
  return [...YEARS];
}
