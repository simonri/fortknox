/**
 * Owner-value stub (RULINGS ruling 1) of Accounted's src/lib/salary/calculation-policy.ts (salary.api.03): the
 * calculation-policy options, keys and defaults the settings salary section (SalarySettingsContent, tenancy.web.01)
 * renders, copied verbatim. DEFAULT_SALARY_CALCULATION_POLICY is the value SalaryCalculationPolicySchema.parse({})
 * resolves to (every option's first value), spelled out; the zod schemas stay with salary. Pinned by
 * apps/web/src/lib/settings/owner-value-stubs.test.ts; row docs/port/manifest/stubs/tenancy.csv.
 */

export const SALARY_CALCULATION_POLICY_OPTIONS = {
  partial_month: ["workdays", "annual_calendar_days"],
  sick_rate: ["daily_divisor", "annual_hourly"],
  long_leave: ["workdays", "calendar_after_five_workdays"],
  leave_context: ["all_registered", "through_deviation_end"],
  net_rounding: ["up", "nearest"],
  one_off_tax_rounding: ["truncate", "nearest"],
} as const;

export type SalaryCalculationPolicyKey =
  keyof typeof SALARY_CALCULATION_POLICY_OPTIONS;

export const SALARY_CALCULATION_POLICY_KEYS = Object.keys(
  SALARY_CALCULATION_POLICY_OPTIONS,
) as SalaryCalculationPolicyKey[];

/** z.infer<typeof SalaryCalculationPolicySchema>: every key present. */
export type SalaryCalculationPolicy = {
  [K in SalaryCalculationPolicyKey]: (typeof SALARY_CALCULATION_POLICY_OPTIONS)[K][number];
};

/** The historical engine behaviour, spelled out. */
export const DEFAULT_SALARY_CALCULATION_POLICY: SalaryCalculationPolicy = {
  partial_month: "workdays",
  sick_rate: "daily_divisor",
  long_leave: "workdays",
  leave_context: "all_registered",
  net_rounding: "up",
  one_off_tax_rounding: "truncate",
};
