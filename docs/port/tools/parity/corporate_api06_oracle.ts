/**
 * Oracle for corporate.api.06: the formation documents built from the founder's answers, as Word and as PDF, and bolaget.md. Recorded by
 * docs/port/tools/parity/record_corporate_api06.py.
 */

import { formationAnswersSchema } from "@/lib/formation/answers";
import { buildFormationDocument } from "@/lib/formation/documents";
import { buildBolagetMarkdown } from "@/lib/formation/documents/bolaget-md";
import * as facts from "@/lib/formation/documents/facts";
import * as format from "@/lib/formation/documents/format";
import { documentXml, renderDocx } from "@/lib/formation/docx";
import { FormationPdf } from "@/lib/formation/pdf";
import * as mark from "@/lib/signing/bankid-mark";
import { pages } from "./react_pdf_texts";

/** Only the product's name differs in Fortknox. */
const branded = <T>(value: T): T =>
  JSON.parse(
    JSON.stringify(value).replaceAll("från Accounted", "från Fortknox"),
  );

export function documents(raw: unknown, ctx: any, slugs: string[]) {
  const a = formationAnswersSchema.parse(raw);
  return branded({
    documents: Object.fromEntries(
      slugs.map((slug) => [slug, buildFormationDocument(slug, a, ctx)]),
    ),
    markdown: buildBolagetMarkdown(a, ctx),
    firstYear: facts.firstFiscalYear(a, ctx.today),
    firstYearSentence: facts.firstFiscalYearSentence(a),
    ranges: facts.shareRanges(a).map((r) => facts.rangeText(r)),
  });
}

export function numbers(value: number) {
  return {
    kr: format.kr(value),
    kronor: format.kronor(value),
    count: format.count(value),
    percent: format.percentText(value),
  };
}

/** The Word markup and what the PDF prints of a document of the model; the whole .docx too when `whole`. */
export async function files(doc: any, whole: boolean) {
  return {
    xml: documentXml(doc),
    printed: pages(FormationPdf({ doc })),
    docx: whole ? Buffer.from(await renderDocx(doc)).toString("base64") : null,
  };
}

export function bankidMark() {
  return { ...mark };
}
