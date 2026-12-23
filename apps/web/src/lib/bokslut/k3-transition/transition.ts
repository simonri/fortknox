// Owner-value copy (K3_RELIEF_RULES and its type) of Accounted's src/lib/bokslut/k3-transition/transition.ts
// for the year-end cards (bookkeeping.web.10). Closing owns the file and replaces this copy with its port. Row:
// docs/port/manifest/stubs/bookkeeping.csv.

/**
 * The relief rules of 35.21-35.29 and 35.34 a company may apply (35.27,
 * deferred tax, is its own choice), with the wording the 35.31 note uses.
 */
export const K3_RELIEF_RULES = [
  {
    code: "35.21",
    label:
      "Finansiella tillgångar och skulder som enligt K3 skulle ha tagits bort från balansräkningen redovisas fram till avyttring eller reglering (punkt 35.21).",
  },
  {
    code: "35.22",
    label:
      "Koncernbidrag som inte redovisats som bokslutsdisposition har inte klassificerats om (punkt 35.22).",
  },
  {
    code: "35.23",
    label:
      "Indirekta tillverkningskostnader har inte räknats in i anskaffningsvärdet för tillgångar från före övergången (punkt 35.23).",
  },
  {
    code: "35.24",
    label:
      "Rörelseförvärv före övergången har inte räknats om enligt kapitel 19 (punkt 35.24).",
  },
  {
    code: "35.25",
    label:
      "Kapitel 26 har inte tillämpats på egetkapitalinstrument som tilldelats före övergången (punkt 35.25).",
  },
  {
    code: "35.26",
    label:
      "Ackumulerade omräkningsdifferenser har bestämts till noll vid övergången (punkt 35.26).",
  },
  {
    code: "35.28",
    label:
      "Finansiella leasingavtal som tidigare redovisats som operationella har värderats till det återstående värdet enligt avtalet (punkt 35.28).",
  },
  {
    code: "35.29",
    label:
      "Utgifter för nedmontering, bortforsling och återställande har beräknats vid tidpunkten för övergång (punkt 35.29).",
  },
  {
    code: "35.34",
    label:
      "Andelar i dotter-, intresse- och gemensamt styrda företag har tagits upp till det redovisade värdet i föregående årsredovisning (punkt 35.34).",
  },
] as const;

export type K3ReliefRule = (typeof K3_RELIEF_RULES)[number]["code"];
