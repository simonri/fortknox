// The TypeScript side of the SQL-versus-TS tables of platform.tests.09 part 2, read at the pin:
// tests/pg/ore-settlement-residual-parity.pg.test.ts (oreSettlementResidual, fxDeviationTooLarge and the band constants)
// and tests/pg/org-number-key.pg.test.ts (orgNumberKey, partyOrgKey, normalizeOrgNumber over the written forms).
// The Python ports and the kept SQL functions are pinned to these answers (record_platform_owner_values.py).
import {
  FX_SAME_DOCUMENT_LIMIT,
  fxDeviationTooLarge,
} from "@/lib/bookkeeping/fx-settlement";
import { oreSettlementResidual } from "@/lib/bookkeeping/ore-rounding";
import {
  normalizeOrgNumber,
  orgNumberKey,
  partyOrgKey,
} from "@/lib/invariants/org-number";
import { ORE_ROUNDING_SETTLEMENT_MAX } from "@/lib/money";

const ORE_PAIRS: Array<[number, number]> = [
  [100, 100],
  [100, 99.01],
  [100, 99],
  [100, 98.99],
  [100, 100.99],
  [100, 101],
  [100, 101.01],
  [100, 100.5],
  [533.75, 534],
  [533.75, 533],
  [0.5, 0],
  [0, 0.99],
  [12345.67, 12346],
  [1.005, 1],
  [1.004, 1],
];

const FX_PAIRS: Array<[number, number]> = [
  [1100, 1000],
  [1100.01, 1000],
  [900, 1000],
  [899.99, 1000],
  [2161.94, 1965.4],
  [2161.95, 1965.4],
  [-950, -1000],
  [-800, -1000],
  [5700, 11300],
];

const LEGAL = "5566778899";
const PERSON = "8003740118";

const WRITTEN_FORMS: Array<string | null> = [
  LEGAL,
  "556677-8899",
  "556677 8899",
  " 556677 - 8899 ",
  `16${LEGAL}`,
  "16556677-8899",
  `83${LEGAL}`,
  `${LEGAL}01`,
  `BE${LEGAL}`,
  `FR${LEGAL}`,
  `be${LEGAL}`,
  "NO 923 609 016",
  PERSON,
  "800374-0118",
  "800374+0118",
  "800374 + 0118",
  `19${PERSON}`,
  "19800374-0118",
  `18${PERSON}`,
  `20${PERSON}`,
  "5566778898",
  "12345",
  "55667788990",
  "saknas",
  "-",
  "",
  null,
];

export function tests09Values(): unknown {
  const edge = 100 + ORE_ROUNDING_SETTLEMENT_MAX;
  return {
    ORE_ROUNDING_SETTLEMENT_MAX,
    FX_SAME_DOCUMENT_LIMIT,
    ore: ORE_PAIRS.map(([owed, bank]) => ({
      owed: String(owed),
      bank: String(bank),
      residual: oreSettlementResidual(owed, bank),
    })),
    oreEdge: {
      edge: String(edge),
      over: oreSettlementResidual(100, edge),
      under: oreSettlementResidual(edge, 100),
    },
    fx: FX_PAIRS.map(([sek, booked]) => ({
      sek: String(sek),
      booked: String(booked),
      tooLarge: fxDeviationTooLarge(sek, booked),
    })),
    fxLimitEdge: fxDeviationTooLarge(1000 * (1 + FX_SAME_DOCUMENT_LIMIT), 1000),
    orgForms: WRITTEN_FORMS.map((form) => ({
      form,
      orgNumberKey: orgNumberKey(form),
      partyOrgKey: partyOrgKey(form),
      normalizeOrgNumber: normalizeOrgNumber(form),
    })),
  };
}
