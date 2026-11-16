import { describe, expect, it } from "vitest";
import { HUE_DOT_CLASS } from "./template-group-colors";

// Pins the typed stub value to Accounted's src/lib/bookkeeping/template-group-colors.ts (RULINGS 1) until
// bookkeeping.api.08 replaces the stub file with the port.
describe("HUE_DOT_CLASS stub value", () => {
  it("matches Accounted's hue dot classes", () => {
    expect(HUE_DOT_CLASS).toEqual({
      green: "bg-emerald-500",
      blue: "bg-sky-500",
      amber: "bg-amber-500",
      rose: "bg-rose-400",
      violet: "bg-violet-500",
      teal: "bg-teal-500",
      slate: "bg-slate-400",
    });
  });
});
