/**
 * Oracle for corporate.api.07 part 1: what a signing says and prints: its moments, the logo and the initials, the texts of the BankID app
 * and the Signeringsbevis. Recorded by docs/port/tools/parity/record_corporate_api07.py.
 */

import * as certificate from "@/lib/signing/certificate-pdf";
import * as format from "@/lib/signing/format";
import * as logo from "@/lib/signing/logo";
import * as subjects from "@/lib/signing/subjects";
import * as visible from "@/lib/signing/visible-data";
import { pages } from "./react_pdf_texts";

const answer = (fn: () => string) => {
  try {
    return fn();
  } catch {
    return null;
  }
};

export function moment(iso: string) {
  return {
    moment: answer(() => format.formatSigningMoment(iso)),
    short: answer(() => format.formatSigningShortMoment(iso)),
    day: answer(() => format.stockholmDay(iso)),
  };
}

export function names(company: string, given: string, surname: string) {
  return {
    initials: logo.companyInitials(company),
    genitive: certificate.swedishGenitive(company),
    bankid: certificate.bankIdInitials(given, surname),
    several: certificate.signersInitials(
      Array.from({ length: company.length % 9 }, () => ({
        givenName: given,
        surname,
      })),
    ),
    matches: subjects.bankIdNameMatchesSlot(company, given, surname),
    safe: visible.markdownSafe(company),
  };
}

export function logos(
  url: string | null,
  width: number,
  height: number,
  box: any,
) {
  const drawn = { dataUrl: "data:image/png;base64,AA", width, height };
  return {
    fitted: logo.fitLogo(drawn, box),
    mail: logo.mailLogo(url, drawn),
    bare: certificate.bareUrl(url ?? ""),
  };
}

export function shown(
  input: any,
  subject: any,
  role: string | null,
  payload: any,
) {
  const statement = subjects.subjectStatement(
    subject,
    { role_label: role } as any,
    input.companyName,
  );
  return {
    statement: statement ?? null,
    visible: visible.buildUserVisibleData({
      ...input,
      roleLabel: role,
      statement,
    }),
    hidden: visible.buildUserNonVisibleData(payload),
  };
}

export function signature(xml: string, hidden: string) {
  return {
    binds: visible.signatureBindsPayload(xml, hidden),
    text: visible.signedVisibleText(xml),
  };
}

export function bevis(data: any) {
  return pages(certificate.SigningCertificatePDF(data))[0];
}
