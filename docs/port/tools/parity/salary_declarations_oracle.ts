/**
 * The salary declaration files (KU10, AGI) take the employee's personnummer ENCRYPTED and decrypt it while writing
 * the file. A recorded ciphertext would only decrypt under the recording's key, so these wrappers take the
 * plaintext and encrypt it first (encryptPersonnummer); the Python test does the same with its own key, and both
 * generators then decrypt their own ciphertext. A case whose `personnummer` is not a string is passed through as is
 * (the generators' decrypt failure path). The AGI stamps its Skapad from the clock, so agiXmlAt runs it with the
 * clock frozen at `nowIso` (as salary_payment_oracle.ts does).
 * Python: api.salary.ku10_generator.generate_ku10_xml, api.salary.agi.xml_generator.{generate_agi_xml,
 * build_individuppgifter_snapshot}.
 */

import {
  buildIndividuppgifterSnapshot,
  generateAGIXml,
} from "@/lib/salary/agi/xml-generator";
import { generateKU10Xml } from "@/lib/salary/ku/ku10-generator";
import { encryptPersonnummer } from "@/lib/salary/personnummer";

type WithPnr = { personnummer?: unknown };

function encrypted<T extends WithPnr>(rows: T[]): T[] {
  return rows.map((row) =>
    typeof row.personnummer === "string" && !row.personnummer.startsWith("raw:")
      ? { ...row, personnummer: encryptPersonnummer(row.personnummer) }
      : typeof row.personnummer === "string"
        ? { ...row, personnummer: row.personnummer.slice(4) }
        : row,
  );
}

export function ku10Xml(...args: Parameters<typeof generateKU10Xml>): string {
  const [company, employees] = args;
  return generateKU10Xml(company, encrypted(employees));
}

function frozenAt<T>(nowIso: string, run: () => T): T {
  const RealDate = globalThis.Date;
  const frozen = new RealDate(nowIso).getTime();
  class FrozenDate extends RealDate {
    constructor(...args: unknown[]) {
      if (args.length === 0) super(frozen);
      else super(...(args as [string]));
    }
    static now(): number {
      return frozen;
    }
  }
  globalThis.Date = FrozenDate as DateConstructor;
  try {
    return run();
  } finally {
    globalThis.Date = RealDate;
  }
}

export function agiXmlAt(
  nowIso: string,
  ...args: Parameters<typeof generateAGIXml>
): string {
  const [company, employees, totals, isCorrection] = args;
  return frozenAt(nowIso, () =>
    generateAGIXml(company, encrypted(employees), totals, isCorrection),
  );
}

export function individuppgifterSnapshot(
  ...args: Parameters<typeof buildIndividuppgifterSnapshot>
): ReturnType<typeof buildIndividuppgifterSnapshot> {
  return buildIndividuppgifterSnapshot(encrypted(args[0]));
}
