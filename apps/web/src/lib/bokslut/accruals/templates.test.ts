import { describe, expect, it } from "vitest";
import { PERIODISERING_TEMPLATES } from "./templates";

/**
 * Pins the owner-value stub PERIODISERING_TEMPLATES to the catalogue Accounted's src/lib/bokslut/accruals/templates.ts
 * spells (RULINGS ruling 1). The closing module replaces the stub file with its port and keeps the value.
 */
describe("owner-value stub: accruals templates", () => {
  it("PERIODISERING_TEMPLATES lists the eight one-click patterns with their BAS defaults, in order", () => {
    expect(PERIODISERING_TEMPLATES).toEqual([
      {
        kind: "prepaid_rent",
        name: "Förutbetald hyra",
        hint: "Hyra som löper över årsskiftet (t.ex. lokalhyra för januari betald i december).",
        side: "prepaid",
        prepaid_account: "1710",
        expense_account: "5010",
      },
      {
        kind: "prepaid_insurance",
        name: "Förutbetald försäkring",
        hint: "Försäkringspremie för kommande räkenskapsår, betald i förskott.",
        side: "prepaid",
        prepaid_account: "1710",
        expense_account: "6310",
      },
      {
        kind: "prepaid_subscription",
        name: "Förutbetald prenumeration",
        hint: "Mjukvara, licens eller medlemskap som löper över årsskiftet.",
        side: "prepaid",
        prepaid_account: "1710",
        expense_account: "5800",
      },
      {
        kind: "other_prepaid_expense",
        name: "Övrig förutbetald kostnad",
        hint: "Annan kostnad betald i förskott för nästa räkenskapsår; ange kostnadskontot.",
        side: "prepaid",
        prepaid_account: "1790",
      },
      {
        kind: "accrued_expense",
        name: "Upplupen kostnad",
        hint: "Kostnad som hör till året men faktureras först nästa år; ange kostnadskontot.",
        side: "accrued",
        accrued_account: "2990",
      },
      {
        kind: "deferred_revenue",
        name: "Förutbetald intäkt",
        hint: "Kund har betalat för en tjänst eller prenumeration som avser nästa räkenskapsår.",
        side: "deferred_revenue",
        deferred_account: "2970",
        revenue_account: "3000",
      },
      {
        kind: "accrued_interest_expense",
        name: "Upplupen ränta",
        hint: "Räntekostnad som löpt under perioden men ännu inte fakturerats av banken.",
        side: "accrued_interest",
        accrued_account: "2960",
        expense_account: "8410",
      },
      {
        kind: "accrued_utilities",
        name: "Upplupna förbrukningar",
        hint: "El, vatten, sophämtning eller bredband: kostnaden har uppstått men fakturan dröjer.",
        side: "accrued_utility",
        accrued_account: "2990",
        expense_account: "5020",
      },
    ]);
  });
});
