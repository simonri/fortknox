/**
 * Oracle for corporate.api.02 (part 1): the KU31 file and the checks every Kontrolluppgifter file shares.
 * Recorded by docs/port/tools/parity/record_corporate_api02_ku31_xml.py.
 */

import * as ku31 from "@/lib/bolaget/capital/ku31-xml";

export function file(input: any) {
  const issues = ku31.validateKu31File(input);
  return { issues, xml: issues.length > 0 ? null : ku31.buildKu31Xml(input) };
}

export function common(input: any) {
  return ku31.validateKuCommon(input, "KU20");
}

export function identity(value: string) {
  return ku31.personIdentityKind(value);
}
