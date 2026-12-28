/**
 * Oracle for corporate.api.02 (part 2): the aktiebok as CSV, how a kontrolluppgift names its recipient, the minutes (their
 * sentences, their content and their PDF), what an election does to the roles and the disposition sentence. The payloads each
 * decision parses to are recorded beside the result, for a port that runs before payloads.ts does.
 * Recorded by docs/port/tools/parity/record_corporate_api02_minutes.py.
 */

import {
  kuRecipientIdentity,
  splitName,
  stockholmTimestamp,
} from "@/lib/bolaget/capital/ku31";
import { aktiebokCsv } from "@/lib/bolaget/csv";
import * as disposition from "@/lib/bolaget/meetings/disposition-sentence";
import {
  changesRoles,
  registerEffectsFrom,
} from "@/lib/bolaget/meetings/effects";
import { MinutesPDF } from "@/lib/bolaget/meetings/minutes-pdf";
import {
  buildMinutesPdfData,
  minutesFilename,
} from "@/lib/bolaget/meetings/minutes-pdf-data";
import { decisionText } from "@/lib/bolaget/meetings/minutes-text";
import { parseDecisionPayload } from "@/lib/bolaget/meetings/payloads";

export function csv(data: any, view: any) {
  return aktiebokCsv(data, view);
}

export function recipient(name: string, personnummer: string, party: any) {
  const split = splitName(name);
  return {
    split: [split.first, split.last],
    identity: kuRecipientIdentity(
      "p",
      name,
      new Map(personnummer ? [["p", personnummer]] : []),
      new Map(party ? [["p", party]] : []),
    ),
  };
}

export function timestamp(iso: string) {
  return stockholmTimestamp(new Date(iso));
}

function parsedPayload(decision: any) {
  const parsed = parseDecisionPayload(decision.kind, decision.payload);
  return parsed.ok
    ? { ok: true, payload: parsed.payload }
    : { ok: false, payload: {} };
}

export function text(decision: any, ctx: any) {
  return {
    parsed: parsedPayload(decision),
    text: decisionText(decision, ctx),
  };
}

export function effects(roles: any, decisions: any[], meetingDate: string) {
  const view = registerEffectsFrom(roles, decisions, meetingDate);
  return {
    parsed: decisions.map(parsedPayload),
    view,
    changes: changesRoles(view),
  };
}

export function sentence(stored: string | null, dividend: number) {
  return {
    generated:
      stored !== null && disposition.isGeneratedDispositionText(stored),
    without: disposition.proposalTextWithoutAmounts(stored, dividend),
    stated: disposition.statedDividend(dividend),
  };
}

function ownText(node: any): string {
  if (Array.isArray(node)) return node.map(ownText).join("");
  return typeof node === "string" || typeof node === "number"
    ? String(node)
    : "";
}

/** Every text of the element tree, page by page: the file's own text is hyphenated English-style where a line wraps. */
function walk(node: any, pages: string[][]): void {
  if (Array.isArray(node)) {
    for (const child of node) walk(child, pages);
    return;
  }
  if (typeof node !== "object" || node === null) return;
  if (typeof node.type === "function") {
    walk(node.type(node.props), pages);
    return;
  }
  if (node.type === "PAGE") pages.push([]);
  if (node.type === "TEXT") {
    const own = ownText(node.props.children);
    if (own) pages.at(-1)!.push(own);
    return;
  }
  walk(node.props.children, pages);
}

export function minutes(view: any, company: any, generatedAt: string) {
  const data = buildMinutesPdfData(view, company, generatedAt);
  const pages: string[][] = [];
  walk(MinutesPDF({ data }), pages);
  return { data, filename: minutesFilename(view), pages };
}
