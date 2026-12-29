// Port of Accounted's src/lib/bolaget/meetings/types.ts: the enums the pickers read. Web copy (services/api has api/corporate/meetings/types.py).

export const MEETING_KINDS = [
  "arsstamma",
  "extra_stamma",
  "styrelsemote",
  "per_capsulam",
] as const;

export const DECISION_KINDS = [
  "faststallande_rr_br",
  "resultatdisposition",
  "utdelning",
  "ansvarsfrihet",
  "val_styrelse",
  "val_revisor",
  "arvoden",
  "andrad_bolagsordning",
  "nyemission",
  "fondemission",
  "minskning",
  "optioner",
  "aterbetalning_villkorat_tillskott",
  "ovrigt",
] as const;
export type DecisionKind = (typeof DECISION_KINDS)[number];

export const DECISION_OUTCOMES = ["bifallen", "avslagen", "bordlagd"] as const;

export const ATTENDEE_CAPACITIES = [
  "aktieagare",
  "ombud",
  "styrelseledamot",
  "styrelsesuppleant",
  "vd",
  "revisor",
  "ovrig",
] as const;
