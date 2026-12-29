/**
 * Oracle for corporate.api.05 (part 2): the registers as the doors answer them, the schedule and the view of an agreement, and the
 * årsredovisning texts of the commitments. Recorded by docs/port/tools/parity/record_corporate_api05.py.
 */

import {
  checkCorrection,
  replayShareRegister,
  ShareRegisterError,
  summarizeHoldings,
} from "@/lib/bolaget/register-state";
import {
  rolesView,
  shareEventsView,
  shareRegisterView,
} from "@/lib/bolaget/view";
import { agreementView } from "@/lib/commitments/agreements";
import { registerNoteTexts } from "@/lib/commitments/note-text";
import {
  manualAgreementSchedule,
  manualDeadlineNote,
} from "@/lib/commitments/schedule";

/** The candidates the register takes, in the order they are offered. */
function grown(candidates: any[]) {
  const events: any[] = [];
  for (const candidate of candidates) {
    try {
      if (candidate.corrects_event_id)
        checkCorrection(events, candidate.corrects_event_id);
      replayShareRegister([...events, candidate]);
      events.push(candidate);
    } catch (e) {
      if (!(e instanceof ShareRegisterError)) throw e;
    }
  }
  return events;
}

export function views(input: any) {
  const events = grown(input.candidates);
  const all = [...events, ...input.stored];
  const replay = replayShareRegister(all, null, { notes: "collect" });
  const data: any = {
    as_of: input.as_of,
    is_avstamningsbolag: false,
    setup_completed_at: null,
    classes: input.classes,
    events: all,
    replay,
    summary: summarizeHoldings(replay.ranges, input.classes),
    parties: new Map(input.parties.map((p: any) => [p.party_id, p])),
    reconciliation: null,
    note_problems: replay.noteProblems,
  };
  return {
    register: shareRegisterView(data, input.roles),
    events: shareEventsView(data),
    roles: input.roles ? rolesView(input.roles) : null,
  };
}

export function schedule(terms: any, today: string) {
  const { obligations, deadlines } = manualAgreementSchedule(terms, today);
  return {
    obligations: obligations.map(({ dueOn, ...o }) => ({
      due_on: dueOn,
      ...o,
    })),
    deadlines: deadlines.map((d) => {
      const { dueOn, ...rest } = d;
      return {
        due_on: dueOn,
        ...rest,
        note: manualDeadlineNote(terms.title, d),
      };
    }),
  };
}

export function agreement(
  row: any,
  obligations: any[],
  deadlines: any[],
  today: string,
) {
  return agreementView(
    row,
    obligations,
    new Map(deadlines.map((d) => [d.source_key, d])),
    today,
  );
}

export function notes(
  securities: any[],
  groupLinks: any[],
  balanceDate: string,
) {
  return registerNoteTexts(securities, groupLinks, balanceDate);
}
