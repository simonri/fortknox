/**
 * What an SIE import does to the company's chart of accounts, as the API counts it
 * (services/api/src/api/sie/chart_plan.py).
 */
export interface ChartPlan {
  /** Distinct mapped target accounts absent from chart_of_accounts today. */
  toCreate: number;
  /** Distinct mapped target accounts already present in chart_of_accounts. */
  existing: number;
  /** First few accounts that will be created, for the preview card. */
  sample: { number: string; name: string }[];
}
