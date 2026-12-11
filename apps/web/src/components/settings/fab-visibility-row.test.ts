/**
 * Port of Accounted's src/components/settings/__tests__/fab-visibility-row.test.ts (tenancy.web.08).
 * Fortknox: next/navigation's router is the app router (lib/navigation/app-router), the toast hook is the kit's, and
 * looksSwedish is a private copy of Accounted's scripts/checks/swedish-ui-literal.mjs check, as in
 * agent-memory-panel-language.test.ts.
 *
 * The account setting for the floating button in the corner names the button
 * the person has: the built-in assistant's, or the support's in a company
 * without that assistant.
 */
import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";
import en from "@/messages/en.json";
import sv from "@/messages/sv.json";
import { renderInLocale, visibleText } from "@/tests/i18n-render";

vi.mock("@/lib/navigation/app-router", () => ({
  useAppRouter: () => ({ refresh: vi.fn() }),
}));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: vi.fn() }),
}));

import { FabVisibilityRow } from "./FabVisibilityRow";

const SWEDISH_LETTERS = /[åäöÅÄÖ]/;
const SWEDISH_FUNCTION_WORDS =
  /(?:^|[^\p{L}\p{N}_])(?:och|eller|inte|ej|alla|att|som|ska|ingen|inga|konto|konton|sida|sidan|visar|av|kunde|finns|spara|avbryt)(?=$|[^\p{L}\p{N}_])/iu;
const CODE_TOKEN = /^\S*[./:_#@=\\]\S*$/;

/** True when `text` reads as Swedish prose rather than code or English (swedish-ui-literal.mjs looksSwedish). */
function looksSwedish(text: string): boolean {
  const trimmed = text.trim();
  if (!/\p{L}{2}/u.test(trimmed) || CODE_TOKEN.test(trimmed)) return false;
  return SWEDISH_LETTERS.test(trimmed) || SWEDISH_FUNCTION_WORDS.test(trimmed);
}

const row = (locale: "sv" | "en", support?: boolean) =>
  visibleText(
    renderInLocale(
      createElement(FabVisibilityRow, support === undefined ? {} : { support }),
      locale,
    ),
  );

describe("FabVisibilityRow", () => {
  it("names the assistant button by default", () => {
    const text = row("sv");
    expect(text).toContain(sv.settings_assistant.fab_title);
    expect(text).not.toContain(sv.settings_assistant.fab_support_title);
  });

  it("names the support button where the corner holds that one", () => {
    const text = row("sv", true);
    expect(text).toContain(sv.settings_assistant.fab_support_title);
    expect(text).not.toContain(sv.settings_assistant.fab_title);
  });

  it("shows no Swedish in the English locale, for either button", () => {
    for (const support of [false, true]) {
      const text = row("en", support);
      expect(text).toContain(
        support
          ? en.settings_assistant.fab_support_title
          : en.settings_assistant.fab_title,
      );
      expect(text.filter((line) => looksSwedish(line))).toEqual([]);
    }
  });

  it("the toast of a hidden support button says where it is turned on again", () => {
    expect(sv.support_link.ask_fab_hidden_description).toContain("Ditt konto");
    expect(en.support_link.ask_fab_hidden_description).toContain(
      "Your account",
    );
  });
});
