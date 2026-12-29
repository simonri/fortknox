/**
 * Oracle for corporate.api.06 (part 1): the formation documents built from the founder's answers, and bolaget.md. Recorded by
 * docs/port/tools/parity/record_corporate_api06.py.
 */

import { formationAnswersSchema } from "@/lib/formation/answers";
import { buildFormationDocument } from "@/lib/formation/documents";
import { buildBolagetMarkdown } from "@/lib/formation/documents/bolaget-md";
import * as facts from "@/lib/formation/documents/facts";
import * as format from "@/lib/formation/documents/format";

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
