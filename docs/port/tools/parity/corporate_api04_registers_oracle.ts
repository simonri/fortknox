/**
 * Oracle for corporate.api.04 (part 2): the aktiebok grown entry by entry, what its printouts say, and how a typed name finds a register
 * person. Recorded by docs/port/tools/parity/record_corporate_api04_registers.py.
 */

import { AktiebokPDF, AktiebrevPDF, HolderExtractPDF } from "@/lib/bolaget/pdf";
import {
  buildAktiebokPdfData,
  buildAktiebrevData,
  buildHolderExtractData,
  companyCategory,
} from "@/lib/bolaget/pdf-data";
import {
  maskForeignId,
  matchRegisterPerson,
  personNameWords,
} from "@/lib/bolaget/people";
import {
  checkCorrection,
  nextFreeShareNumber,
  replayShareRegister,
  ShareRegisterError,
  summarizeHoldings,
} from "@/lib/bolaget/register-state";
import { pages } from "./react_pdf_texts";

function refusal(check: () => void) {
  try {
    check();
    return null;
  } catch (e) {
    if (!(e instanceof ShareRegisterError)) throw e;
    return { code: e.code, message: e.message, event_number: e.eventNumber };
  }
}

/** The candidates the register takes, in the order they are offered, and why it refuses the rest. */
function grown(candidates: any[]) {
  const events: any[] = [];
  const refusals = candidates.map((candidate) => {
    const refused = refusal(() => {
      if (candidate.corrects_event_id)
        checkCorrection(events, candidate.corrects_event_id);
      replayShareRegister([...events, candidate]);
    });
    if (!refused) events.push(candidate);
    return refused;
  });
  return { events, refusals };
}

function answer(r: any) {
  return {
    ranges: r.ranges,
    annotations: r.annotations,
    total_shares: r.totalShares,
    note_problems: r.noteProblems,
  };
}

export function replay(
  candidates: any[],
  stored: any[],
  classes: any[],
  asOf: string,
) {
  const { events, refusals } = grown(candidates);
  const now = replayShareRegister(events);
  const collected = replayShareRegister([...events, ...stored], null, {
    notes: "collect",
  });
  return {
    refusals,
    now: answer(now),
    as_of:
      refusal(() => replayShareRegister(events, asOf)) ??
      answer(replayShareRegister(events, asOf)),
    collected: answer(collected),
    summary: summarizeHoldings(now.ranges, classes as any),
    next: nextFreeShareNumber(now.ranges),
  };
}

export function documents(input: any) {
  const { events } = grown(input.candidates);
  const parties = new Map<string, any>(
    input.parties.map((p: any) => [p.party_id, p]),
  );
  const replayed = replayShareRegister(events);
  const register: any = {
    as_of: input.as_of,
    classes: input.classes,
    events,
    parties,
    replay: replayed,
    summary: summarizeHoldings(replayed.ranges, input.classes),
  };
  const full = input.full
    ? new Map<string, string>(Object.entries(input.full))
    : undefined;
  const options = { fullPersonnummer: full, generatedAt: input.generated_at };
  const roles = input.roles as any;
  const aktiebok = buildAktiebokPdfData(
    register,
    roles,
    input.company,
    options,
  );
  const extracts = input.parties.map(
    (p: any) =>
      buildHolderExtractData(register, p.party_id, input.company, options)!,
  );
  const brevs = events.map((e) =>
    buildAktiebrevData(
      e,
      register,
      replayShareRegister(events, e.event_date),
      roles,
      input.company,
      full,
    ),
  );
  return {
    aktiebok,
    aktiebok_pages: pages(AktiebokPDF({ data: aktiebok })),
    extracts,
    extract_pages: extracts.map((data: any) =>
      pages(HolderExtractPDF({ data })),
    ),
    aktiebrev: brevs,
    aktiebrev_pages: brevs.map((data) =>
      data ? pages(AktiebrevPDF({ data })) : null,
    ),
  };
}

export function names(register: string[], typed: string) {
  const people = register.map((display_name, id) => ({ id, display_name }));
  return {
    words: personNameWords(typed),
    match: matchRegisterPerson(people, typed)?.id ?? null,
    foreign: maskForeignId(typed),
    category: companyCategory(typed),
  };
}
