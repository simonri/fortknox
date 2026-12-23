/**
 * The KU10 half of salary_declarations_oracle.ts. Its source (lib/salary/ku/ku10-generator.ts) is gone at f55bc8614,
 * so ku10_xml.expected.json.gz stays as recorded at b0b481b9d (when this function lived in salary_declarations_oracle.ts)
 * and a re-record needs a parity copy of that commit. The personnummer is encrypted first, as there.
 * Python: api.salary.ku10_generator.generate_ku10_xml.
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
