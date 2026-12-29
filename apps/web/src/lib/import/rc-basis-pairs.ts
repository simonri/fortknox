/**
 * The web's part of Accounted's src/lib/import/rc-basis-pairs.ts: what a
 * mapping's evidence amounts to once its rows' momskoder are known. The server
 * reads the evidence from the file's vouchers (api.sie.rc_basis_pairs).
 */

import type { RcBasisPairEvidence } from "./types";

/** What an account's evidence amounts to, counting only pairs that report ruta 20-24. */
export interface RcBasisPairFinding {
  /** The legs and offsets of those pairs, ascending (['4535', '4599']). */
  accounts: string[];
  /** How many vouchers book the account beside such a pair. */
  vouchers: number;
  /**
   * Whether the latest of them is at least as recent as the latest voucher
   * whose basis only the account itself can report: the way the file ends up
   * reporting, which the periods still to be declared follow.
   */
  latest: boolean;
}

/**
 * The evidence once it is known which legs report ruta 20-24 in Accounted
 * (`legReports`), or null when no pair beside the account does. A pair counts
 * only when every leg reports: then the pair carries the whole basis and a
 * reverse-charge momskod on the account would carry it again. Where a leg
 * reports elsewhere (4545, ruta 50) or nowhere (4500), the pair is no
 * evidence, and a self-assessed purchase beside it is one more whose basis
 * only the account's momskod reports, like a purchase with no pair at all.
 */
export function rcBasisPairFinding(
  evidence: RcBasisPairEvidence | undefined,
  legReports: (account: string) => boolean,
): RcBasisPairFinding | null {
  if (!evidence) return null;
  const reporting = evidence.pairs.filter((pair) =>
    pair.legs.every(legReports),
  );
  if (reporting.length === 0) return null;
  const lastAt = Math.max(...reporting.map((pair) => pair.lastAt));
  const ownBasisLastAt = Math.max(
    evidence.ownBasisLastAt ?? Number.NEGATIVE_INFINITY,
    ...evidence.pairs
      .filter((pair) => !reporting.includes(pair))
      .map((pair) => pair.lastSelfAssessedAt ?? Number.NEGATIVE_INFINITY),
  );
  return {
    accounts: [
      ...new Set(reporting.flatMap((pair) => [...pair.legs, ...pair.offsets])),
    ].sort(),
    vouchers: reporting.reduce((sum, pair) => sum + pair.vouchers, 0),
    latest: lastAt >= ownBasisLastAt,
  };
}
