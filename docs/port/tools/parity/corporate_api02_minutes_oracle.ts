/**
 * Oracle for corporate.api.02 (part 2): the aktiebok as CSV, how a kontrolluppgift names its recipient, the minutes (their
 * sentences, their content and their PDF), what an election does to the roles and the disposition sentence.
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
import { pages } from "./react_pdf_texts";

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

export function text(decision: any, ctx: any) {
  return decisionText(decision, ctx);
}

export function effects(roles: any, decisions: any[], meetingDate: string) {
  const view = registerEffectsFrom(roles, decisions, meetingDate);
  return {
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

export function minutes(view: any, company: any, generatedAt: string) {
  const data = buildMinutesPdfData(view, company, generatedAt);
  return {
    data,
    filename: minutesFilename(view),
    pages: pages(MinutesPDF({ data })),
  };
}
