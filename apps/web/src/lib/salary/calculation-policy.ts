import { z } from "zod";

/**
 * Company-level payroll calculation conventions (beräkningsprinciper). Port of
 * Accounted's src/lib/salary/calculation-policy.ts; the server twin, with the
 * full description of every convention, is api.salary.calculation_policy.
 *
 * Stored on company_settings.salary_calculation_policy and snapshotted into
 * salary_runs.calculation_params at :calculate. The FIRST value of each
 * option is the default and the historical engine behaviour.
 */
export const SALARY_CALCULATION_POLICY_OPTIONS = {
  partial_month: ["workdays", "annual_calendar_days"],
  sick_rate: ["daily_divisor", "annual_hourly"],
  long_leave: ["workdays", "calendar_after_five_workdays"],
  leave_context: ["all_registered", "through_deviation_end"],
  net_rounding: ["up", "nearest"],
  one_off_tax_rounding: ["truncate", "nearest"],
  vacation_day_value: ["daily_divisor", "percent_4_6"],
} as const;

export type SalaryCalculationPolicyKey =
  keyof typeof SALARY_CALCULATION_POLICY_OPTIONS;

export const SALARY_CALCULATION_POLICY_KEYS = Object.keys(
  SALARY_CALCULATION_POLICY_OPTIONS,
) as SalaryCalculationPolicyKey[];

/** Bare enums, shared by the full schema (with defaults) and the PATCH schema (without). */
const conventions = {
  partial_month: z.enum(SALARY_CALCULATION_POLICY_OPTIONS.partial_month),
  sick_rate: z.enum(SALARY_CALCULATION_POLICY_OPTIONS.sick_rate),
  long_leave: z.enum(SALARY_CALCULATION_POLICY_OPTIONS.long_leave),
  leave_context: z.enum(SALARY_CALCULATION_POLICY_OPTIONS.leave_context),
  net_rounding: z.enum(SALARY_CALCULATION_POLICY_OPTIONS.net_rounding),
  one_off_tax_rounding: z.enum(
    SALARY_CALCULATION_POLICY_OPTIONS.one_off_tax_rounding,
  ),
  vacation_day_value: z.enum(
    SALARY_CALCULATION_POLICY_OPTIONS.vacation_day_value,
  ),
};

/** Full policy: every key present; the defaults reproduce the historical engine. */
export const SalaryCalculationPolicySchema = z
  .object({
    partial_month: conventions.partial_month.default(
      SALARY_CALCULATION_POLICY_OPTIONS.partial_month[0],
    ),
    sick_rate: conventions.sick_rate.default(
      SALARY_CALCULATION_POLICY_OPTIONS.sick_rate[0],
    ),
    long_leave: conventions.long_leave.default(
      SALARY_CALCULATION_POLICY_OPTIONS.long_leave[0],
    ),
    leave_context: conventions.leave_context.default(
      SALARY_CALCULATION_POLICY_OPTIONS.leave_context[0],
    ),
    net_rounding: conventions.net_rounding.default(
      SALARY_CALCULATION_POLICY_OPTIONS.net_rounding[0],
    ),
    one_off_tax_rounding: conventions.one_off_tax_rounding.default(
      SALARY_CALCULATION_POLICY_OPTIONS.one_off_tax_rounding[0],
    ),
    vacation_day_value: conventions.vacation_day_value.default(
      SALARY_CALCULATION_POLICY_OPTIONS.vacation_day_value[0],
    ),
  })
  .strict();

/**
 * PATCH shape: any subset of the conventions, no defaults, so a caller that
 * sends one key cannot silently reset the others.
 */
export const SalaryCalculationPolicyPatchSchema = z
  .object(conventions)
  .partial()
  .strict();

export type SalaryCalculationPolicy = z.infer<
  typeof SalaryCalculationPolicySchema
>;
export type SalaryCalculationPolicyPatch = z.infer<
  typeof SalaryCalculationPolicyPatchSchema
>;

/** The historical engine behaviour, spelled out. */
export const DEFAULT_SALARY_CALCULATION_POLICY: SalaryCalculationPolicy =
  SalaryCalculationPolicySchema.parse({});
