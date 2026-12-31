/**
 * Oracle for arkiv.api.01 (part 2): what a record derives, spelled as the port's dataclasses, and the pages and quotes of a
 * question. Recorded by docs/port/tools/parity/record_arkiv_api01.py.
 */

import { deriveAgreement } from "@/lib/arkiv/agreements/derive";
import { quoteOnPage, selectAskPages } from "@/lib/arkiv/ask";

const snake = (value: any): any => {
  if (Array.isArray(value)) return value.map(snake);
  if (value === null || typeof value !== "object") return value ?? null;
  return Object.fromEntries(
    Object.entries(value).map(([key, inner]) => [
      key.replace(/[A-Z]/g, (c) => `_${c.toLowerCase()}`),
      snake(inner),
    ]),
  );
};

export function derive(
  schemaType: string,
  payload: any,
  reviewFields: string[],
  today: string,
) {
  const out = deriveAgreement({ schemaType, payload, reviewFields, today });
  if (!out) return null;
  return {
    ...snake(out),
    // `hint` and `direction` are optional in the TS and have defaults in the port.
    agreement: {
      ...snake(out.agreement),
      counterparty: { hint: null, ...snake(out.agreement.counterparty) },
      sources: out.agreement.sources,
    },
    obligations: out.obligations.map((o) => ({
      direction: "out",
      ...snake(o),
    })),
  };
}

/** Pages as [text, repeats] pairs, so a fixture of whole contracts stays small. */
export function askPages(
  pages: [string, number][],
  question: string,
  wanted: number[] | null,
) {
  const texts = pages.map(([text, repeats], i) => ({
    pageNo: i + 1,
    text: text.repeat(repeats),
    words: null,
  }));
  return selectAskPages(texts, question, wanted ?? undefined).map(
    (p) => p.pageNo,
  );
}

export { quoteOnPage };
