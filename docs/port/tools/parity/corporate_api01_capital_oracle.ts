/**
 * Oracle for corporate.api.01 (part 2): the dividend split, the fåmansföretag derivation, the lines of the capital
 * verifikat, the beneficial owner proposal, the reconciliation with the settings and the registry snapshot's roles.
 * Recorded by docs/port/tools/parity/record_corporate_api01_capital.py.
 */

import { proposeBeneficialOwners } from "@/lib/bolaget/beneficial-owners";
import { splitDividend } from "@/lib/bolaget/capital/dividend-math";
import { deriveFamansforetag } from "@/lib/bolaget/capital/famans";
import * as postings from "@/lib/bolaget/capital/postings";
import { reconcileWithSettings } from "@/lib/bolaget/reconcile";
import * as ticSeed from "@/lib/bolaget/tic-seed";

export { deriveFamansforetag, reconcileWithSettings, splitDividend };

export function lines(name: string, args: unknown[]) {
  const built = (postings as Record<string, any>)[name](...args);
  return { built, balanced: postings.linesBalance(built) };
}

export function propose(summary: any, parties: Record<string, any>) {
  return proposeBeneficialOwners(
    summary,
    new Map(Object.entries(parties)),
    "2026-01-01",
  );
}

export function snapshot(value: unknown) {
  return {
    listed: ticSeed.listsRepresentatives(value),
    roles: ticSeed.rolesFromTicSnapshot(value),
    rules: ticSeed.signatoryRulesFromTicSnapshot(value),
  };
}
