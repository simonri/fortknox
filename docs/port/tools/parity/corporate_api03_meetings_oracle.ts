/**
 * Oracle for corporate.api.03 (part 1): the rules of a meeting (justering, signers, deadlines, warnings), the agendas, the
 * AGM fields of the årsredovisning and the numbering of the paragraphs.
 * Recorded by docs/port/tools/parity/record_corporate_api03_meetings.py.
 */

import { decisionText } from "@/lib/bolaget/meetings/minutes-text";
import {
  boardAfterElection,
  dividendPerShare,
  justerareState,
  meetingDeadlines,
  meetingWarnings,
  minutesSigners,
  planRoleEffects,
} from "@/lib/bolaget/meetings/rules";
import {
  agmFields,
  boardAttendees,
  defaultItemNumber,
  meetingShape,
  renumber,
} from "@/lib/bolaget/meetings/store";
import {
  buildArsstammaTemplate,
  buildProceduralTemplate,
} from "@/lib/bolaget/meetings/template";

export function rules(
  meeting: any,
  decisions: any[],
  roles: any[],
  boardSize: number,
  today: string,
  rolesChanged: boolean,
) {
  const boardAfter = boardAfterElection(
    planRoleEffects(decisions, roles, meeting.meeting_date),
  );
  return {
    justering: justerareState(meeting, boardSize),
    signers: minutesSigners(meeting, roles),
    deadlines: meetingDeadlines(meeting, decisions, today, {
      roles: rolesChanged,
    }).map(({ dueOn, ...rest }) => ({ ...rest, due_on: dueOn })),
    board_after: boardAfter,
    warnings: meetingWarnings(meeting, decisions, { boardSize, boardAfter }),
  };
}

export function per_share(total: number, shares: number) {
  return dividendPerShare(total, shares);
}

export function arsstamma(input: any) {
  const report = input.annual_report;
  return buildArsstammaTemplate({
    fiscalPeriod: input.fiscal_period,
    annualReport: report && {
      versionId: report.version_id,
      resultatdisposition: report.resultatdisposition,
      proposedDividend: report.proposed_dividend,
      amounts: report.amounts,
    },
    board: input.board,
    auditors: input.auditors,
    discharge: input.discharge,
    totalShares: input.total_shares,
  });
}

export function procedural(kind: any, organ: any) {
  return buildProceduralTemplate(kind, organ);
}

/** The text context is store.ts's plainTextContext, which it does not export. */
export function agm(meeting: any, decisions: any[]) {
  return agmFields(meeting, decisions, (d) =>
    decisionText(d, {
      kind: meeting.kind,
      organ: meeting.organ,
      meeting_date: meeting.meeting_date,
      kallelse_date: meeting.kallelse_date,
      kallelse_method: meeting.kallelse_method,
      chair_name: null,
      secretary_name: null,
      adjuster_names: [],
      justering: justerareState(meetingShape(meeting), 0),
      fiscal_period: null,
      has_auditor: false,
    }),
  );
}

export function numbering(
  decisions: any[],
  movedId: string | null,
  itemNumber: number | null,
) {
  return {
    numbers: [...renumber(decisions, movedId, itemNumber)],
    next: defaultItemNumber(decisions),
  };
}

export function attendees(roles: any) {
  return boardAttendees(roles);
}
