// Port of Accounted's src/lib/formation/answers.ts. Web copy: the shape and the readers; the zod schema with its defaults and
// limits is the server's (services/api has api/corporate/formation/answers.py).
/**
 * The founder's answers for a new aktiebolag with cash share capital: the
 * values verksamt.se's "Registrera aktiebolag med pengar" asks for, plus
 * the few Skatteverket and bank choices that shape the package. Personnummer
 * are sealed on the server before they are stored.
 */

import { roundOre } from "@/lib/money";

export const MIN_SHARE_CAPITAL = 25_000;
export const MAX_FOUNDERS = 3;
export const MAX_NAME_PROPOSALS = 4;

export const BANKS = [
  "seb",
  "swedbank",
  "handelsbanken",
  "nordea",
  "danske",
  "lunar",
  "svea",
  "other",
] as const;
export type BankId = (typeof BANKS)[number];

export type RoleKey = "ledamot" | "suppleant" | "ordforande" | "vd";

export interface FormationPerson {
  id: string;
  type: "person";
  name: string;
  /**
   * What the founder typed (10 or 12 digits). The server never stores it:
   * it seals a valid number and answers the browser with this field empty
   * and `personnummerLast4` set.
   */
  personnummer: string;
  /** The last four digits of the sealed number, for display. */
  personnummerLast4?: string;
  email: string;
  /** Shares this person subscribes for; 0 = not a founder. */
  shares: number;
  roles: RoleKey[];
}

export interface FormationCompanyFounder {
  id: string;
  type: "company";
  name: string;
  orgNumber: string;
  /** Names of the people who sign for that company. */
  signatories: string[];
  shares: number;
  /** People who ultimately control that company, for the beneficial-owner report. */
  controlledBy: string[];
}

export type FormationParty = FormationPerson | FormationCompanyFounder;

export type SignatoryRule = "board" | "board_or_each" | "board_or_two";

export interface FormationAnswers {
  version: 1;
  names: string[];
  /** The rest of the sentence after "Aktiebolaget ska bedriva". */
  description: string;
  /** The municipality (kommun) where the board has its seat. */
  seat: string;
  address: { co: string; street: string; postalCode: string; city: string };
  companyEmail: string;
  contact: { name: string; email: string; phone: string };
  capital: { amount: number; shares: number };
  parties: FormationParty[];
  signatoryRule: SignatoryRule;
  auditor: { has: boolean; name: string };
  /** First month of the fiscal year, 1 = January (calendar year). */
  fiscalYearStartMonth: number;
  /** Run the first fiscal year to the second year-end (up to 18 months) instead of the first. */
  extendFirstYear: boolean;
  noticeByEmail: boolean;
  bank: BankId | null;
  tax: {
    expectedTurnover: number | null;
    expectedProfit: number | null;
    ownerSalary: "now" | "later" | "no";
    vatPeriod: "quarter" | "month" | "year";
  };
}

export function persons(a: FormationAnswers): FormationPerson[] {
  return a.parties.filter((p): p is FormationPerson => p.type === "person");
}

export function founders(a: FormationAnswers): FormationParty[] {
  return a.parties.filter((p) => p.shares > 0);
}

export function boardMembers(a: FormationAnswers): FormationPerson[] {
  return persons(a).filter((p) => p.roles.includes("ledamot"));
}

export function deputies(a: FormationAnswers): FormationPerson[] {
  return persons(a).filter((p) => p.roles.includes("suppleant"));
}

/** The proposed name, or a neutral placeholder before one is given. */
export function primaryName(a: FormationAnswers): string {
  return a.names.find((n) => n.trim().length > 0)?.trim() ?? "Aktiebolaget";
}

/** Quota value per share in kronor (aktiekapital / antal aktier), öre precision. */
export function quotaValue(a: FormationAnswers): number {
  if (a.capital.shares <= 0) return 0;
  return roundOre(a.capital.amount / a.capital.shares);
}
