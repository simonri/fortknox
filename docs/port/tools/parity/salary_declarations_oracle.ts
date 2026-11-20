/**
 * The salary declaration files (KU10, AGI) take the employee's personnummer ENCRYPTED and decrypt it while writing
 * the file. A recorded ciphertext would only decrypt under the recording's key, so these wrappers take the
 * plaintext and encrypt it first (encryptPersonnummer); the Python test does the same with its own key, and both
 * generators then decrypt their own ciphertext. A case whose `personnummer` is not a string is passed through as is
 * (the generators' decrypt failure path). The clock-free generators need nothing else.
 * Python: api.salary.ku10_generator.generate_ku10_xml, api.salary.agi_xml_generator.generate_agi_xml.
 */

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
