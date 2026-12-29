/**
 * Oracle for corporate.api.03 (part 2): the K10 computation, the omkostnadsbelopp read from the aktiebok, the ÅRL 5:18 note,
 * the title of a meeting and the name match between the payroll and the registers.
 * Recorded by docs/port/tools/parity/record_corporate_api03_owner_tax.py.
 */

import { meetingTitle } from "@/lib/bolaget/meetings/view";
import { buildBoardLoansNote } from "@/lib/bolaget/owner-tax/arl-note";
import {
  COST_BASIS_GAP_TEXT_SV,
  costBasisFromRegister,
} from "@/lib/bolaget/owner-tax/cost-basis";
import { computeK10, K10_LINE_KEYS } from "@/lib/bolaget/owner-tax/k10-math";
import { k10Parameters } from "@/lib/bolaget/owner-tax/k10-parameters";
import { nameKey } from "@/lib/bolaget/owner-tax/payroll";

export function k10(input: any) {
  return computeK10({ ...input, params: k10Parameters(2026)! });
}

export function cost_basis(
  partyId: string,
  held: any[],
  events: any[],
  asOf: string,
  contributions: any[],
) {
  return costBasisFromRegister({ partyId, held, events, asOf, contributions });
}

export function board_note(balanceDate: string, loans: any[]) {
  return buildBoardLoansNote(balanceDate, loans);
}

export function title(meeting: any) {
  return meetingTitle(meeting);
}

export function name_key(name: string) {
  return nameKey(name);
}

export function vocabulary() {
  return { gaps: COST_BASIS_GAP_TEXT_SV, lines: [...K10_LINE_KEYS] };
}
