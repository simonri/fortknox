/**
 * Oracle for closing.api.05 (part 2): the K2 and K3 iXBRL documents, the pages they print on, the text helpers, the K3 seams and the
 * layout of the kassaflödesanalys, and of closing.api.08: the preflight (record_closing_api08_preflight.py). An input comes in the port's snake_case keys. Recorded by record_closing_api05_ixbrl.py.
 */

import { certificateRole } from "@/lib/bokslut/ixbrl/certificate-role";
import {
  embedKontrollsumma,
  generateIxbrlDocument,
} from "@/lib/bokslut/ixbrl/document/generate";
import {
  measureMarkup,
  pageHeight,
  paginate,
  printBlock,
} from "@/lib/bokslut/ixbrl/document/print-model";
import {
  escapeAttr,
  escapeText,
  formatPercentAbs,
  formatSekAbs,
  paragraphList,
} from "@/lib/bokslut/ixbrl/document/xml";
import {
  k3CashFlowInput,
  k3ConceptAmounts,
  k3EquityInput,
} from "@/lib/bokslut/ixbrl/k3-adapters";
import { runPreflightChecks } from "@/lib/bokslut/ixbrl/validate/rules";
import { KASSAFLODESANALYS_LAYOUT } from "@/lib/reports/kassaflodesanalys-layout";

/* eslint-disable @typescript-eslint/no-explicit-any */

/** Keyed by movement kind, not by field. */
const DATA_KEYED = new Set(["movements"]);

function camel(value: any): any {
  if (Array.isArray(value)) return value.map(camel);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, each]) => [
      key.replace(/_([a-z])/g, (_, letter) => letter.toUpperCase()),
      DATA_KEYED.has(key) ? each : camel(each),
    ]),
  );
}

function snake(value: any): any {
  if (Array.isArray(value)) return value.map(snake);
  if (value === null || typeof value !== "object") return value;
  return Object.fromEntries(
    Object.entries(value)
      .filter(([, each]) => each !== undefined)
      .map(([key, each]) => [
        key.replace(/(?<=[a-z])[A-Z]/g, (letter) => `_${letter.toLowerCase()}`),
        DATA_KEYED.has(key) ? each : snake(each),
      ]),
  );
}

export function document(input: any): unknown {
  return generateIxbrlDocument(camel(input));
}

export function preflight(input: any, today: string): unknown {
  return runPreflightChecks(camel(input), today);
}

export function pages(markups: string[]): unknown {
  const blocks = markups.map(printBlock);
  return {
    boxes: markups.map((markup) =>
      measureMarkup(markup).map((box) => [box.top, box.height, box.bottom]),
    ),
    height: pageHeight(blocks),
    pages: paginate(blocks).map((page) => [page.html, page.sheets]),
  };
}

export function helpers(text: string, amount: number): unknown {
  return {
    text: escapeText(text),
    attr: escapeAttr(text),
    paragraphs: paragraphList(text),
    role: certificateRole(text),
    sek: formatSekAbs(amount),
    percent: formatPercentAbs(amount),
    checksummed: embedKontrollsumma(
      "<head></head><p></head></p>",
      "abc=",
      "SHA-256",
    ),
  };
}

export function seams(report: any, br: any, framework: "k2" | "k3"): unknown {
  const amounts = k3ConceptAmounts(br, br);
  return {
    rr: amounts.rr,
    br: amounts.br,
    equity: snake(k3EquityInput(report, br, framework)),
    cash_flow: snake(k3CashFlowInput(report)),
  };
}

export function layout(): unknown {
  return KASSAFLODESANALYS_LAYOUT.map((row) => [
    row.key,
    row.section,
    row.kind,
    row.label,
    row.concept,
    row.alwaysShow,
  ]);
}
