// Port of Accounted's src/lib/bolaget/capital/types.ts: the enums the pickers read. Web copy (services/api has api/corporate/capital/types.py).

export const CAPITAL_CHANGE_KINDS = [
  "nyemission",
  "fondemission",
  "minskning",
] as const;

/** The funds a fondemission may draw on (ABL 12:1): fritt eget kapital, reservfond, uppskrivningsfond, överkursfond. */
export const FONDEMISSION_SOURCE_ACCOUNTS = [
  "2091",
  "2097",
  "2086",
  "2085",
] as const;

/** The purposes of a minskning (ABL 20:1). */
export const MINSKNING_PURPOSES = [
  "forlusttackning",
  "aterbetalning",
  "fri_fond",
] as const;
