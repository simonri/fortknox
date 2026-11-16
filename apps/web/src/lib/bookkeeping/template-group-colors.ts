import { PortStub } from "@/lib/port-stub";

/**
 * Stub of Accounted's src/lib/bookkeeping/template-group-colors.ts (bookkeeping.api.08), which AccountChip
 * (web_shell.web.02) reads. HUE_DOT_CLASS is a typed stub value spelled as in the TS (RULINGS 1, pinned by
 * template-group-colors.test.ts); bookkeeping replaces the file with the port.
 */
export type TemplateHue =
  | "green"
  | "blue"
  | "amber"
  | "rose"
  | "violet"
  | "teal"
  | "slate";

export const HUE_DOT_CLASS: Record<TemplateHue, string> = {
  green: "bg-emerald-500",
  blue: "bg-sky-500",
  amber: "bg-amber-500",
  rose: "bg-rose-400",
  violet: "bg-violet-500",
  teal: "bg-teal-500",
  slate: "bg-slate-400",
};

export function accountHue(_account: string | null | undefined): TemplateHue {
  throw new PortStub("src/lib/bookkeeping/template-group-colors.ts:accountHue");
}
