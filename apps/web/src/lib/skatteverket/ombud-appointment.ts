/**
 * Type-only web copy of Accounted's src/lib/skatteverket/ombud-appointment.ts (skatteverket.api.07), for the
 * settings Skatteverket panel (SkatteverketConnectPanel, tenancy.delta.05), which reads the appointment the
 * system-connection route returns. skatteverket ports the module (ombudAppointment, ombudCheckOutcome) at this path.
 * Row: docs/port/manifest/stubs/tenancy.csv.
 */

export type OmbudRole = "lasombud" | "moms_ombud";

/** One behörighet, once the register has answered anything for the company. */
export type OmbudRoleState =
  /** In the ombudsregister, and counting for the company (grantCountsFor). */
  | "granted"
  /** Never granted on this opt-in, while something else is (or was). */
  | "not_included"
  /** It counted on this opt-in and no longer does (withdrawn at Skatteverket, or held back). */
  | "withdrawn"
  /** The last check could not ask Skatteverket. */
  | "error";

/** `predatesOptIn`: a behörighet is active at Skatteverket but was signed before the opt-in, with no BankID proof that lets it count. */
export type OmbudAppointment =
  /**
   * Not appointed: no opt-in, the company's own "Koppla från", or only a
   * grant signed before the opt-in without the BankID proof that lets it count.
   */
  | { state: "none"; predatesOptIn: boolean }
  /** Opted in, and Skatteverket has registered nothing on this opt-in yet. */
  | { state: "waiting"; predatesOptIn: false }
  /** 'appointed': at least one behörighet granted. 'withdrawn': none now, and one was. */
  | {
      state: "appointed" | "withdrawn";
      roles: Record<OmbudRole, OmbudRoleState>;
      predatesOptIn: boolean;
    };

/**
 * What the check on the return from signing through the deep link tells the
 * person, in the words the card uses.
 */
export type OmbudCheckOutcome = "granted" | "waiting";
