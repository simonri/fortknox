import fs from "node:fs";
import path from "node:path";
import type { MouseEvent } from "react";
import { parseSync } from "vite";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type AccountDrilldown,
  accountDrilldownClick,
} from "./drilldown-click";

/**
 * Selecting text in a report must not open the account (crm#1123).
 *
 * Dragging across an amount to copy it fires a click on mouseup. The
 * Resultatrapport row ignored that click, but its check was written inline in
 * that one row, so the Balansrapport, the Resultaträkning/Balansräkning tables
 * and the Saldobalans account cells, each with a handler of its own, still
 * drilled into the account.
 *
 * crm#1279: a report beside its huvudbok while reconciling. Every drill-down
 * row carries a real link to the account, which the handler leaves to the
 * browser, and a ctrl-, cmd- or shift-click elsewhere on the row opens the
 * account in a new tab instead of leaving the report.
 */

afterEach(() => {
  vi.unstubAllGlobals();
});

/**
 * A stand-in for window.getSelection(). `touches` are the nodes the selection
 * intersects, `covers` the ones it contains whole: containsNode answers from
 * one or the other by allowPartialContainment, as the DOM does. An empty text
 * is a collapsed selection, the state a plain click leaves behind.
 */
function stubSelection(
  selection: { text: string; touches?: Element[]; covers?: Element[] } | null,
) {
  vi.stubGlobal("window", {
    open: vi.fn(),
    getSelection: () =>
      selection && {
        isCollapsed: selection.text === "",
        toString: () => selection.text,
        containsNode: (node: Node, allowPartialContainment = false) =>
          (allowPartialContainment
            ? (selection.touches ?? [])
            : (selection.covers ?? [])
          ).includes(node as Element),
      },
  });
}

/**
 * Clicks the drill-down on `currentTarget`, the row or cell carrying the
 * handler. `target` is where the click landed: the row itself unless given.
 * Returns the in-tab navigation; `window.open` records a new tab.
 */
function clickOn(
  currentTarget: Element,
  target: Element = currentTarget,
  keys: { ctrlKey?: boolean; metaKey?: boolean; shiftKey?: boolean } = {},
) {
  const drilldown: AccountDrilldown = {
    href: (account) => `/reports/huvudbok?account=${account}`,
    navigate: vi.fn(),
  };
  accountDrilldownClick(
    drilldown,
    "1930",
  )({ currentTarget, target, ...keys } as unknown as MouseEvent);
  return drilldown.navigate;
}

const HREF = "/reports/huvudbok?account=1930";

const row = { id: "clicked row" } as unknown as Element;
const otherRow = { id: "another row" } as unknown as Element;
// The AccountNumber tooltip renders inside the row in React but is portalled
// to document.body, so React hands its clicks to the row's handler while the
// DOM keeps it outside the row.
const tooltip = {
  id: "account tooltip, portalled out of the row",
} as unknown as Element;

describe("accountDrilldownClick", () => {
  it("opens the account on a plain click", () => {
    stubSelection({ text: "" });
    expect(clickOn(row)).toHaveBeenCalledWith(HREF);
  });

  it("opens the account when the document has no selection", () => {
    stubSelection(null);
    expect(clickOn(row)).toHaveBeenCalledWith(HREF);
  });

  it("stays on the report when the click ends a drag across text in the row", () => {
    // A drag over one amount intersects the row without containing all of it.
    stubSelection({ text: "12 500,00", touches: [row] });
    expect(clickOn(row)).not.toHaveBeenCalled();
  });

  it("opens the account on a plain click on the account tooltip", () => {
    stubSelection({ text: "" });
    expect(clickOn(row, tooltip)).toHaveBeenCalledWith(HREF);
  });

  it("stays on the report when the click ends a drag across text in the account tooltip", () => {
    stubSelection({ text: "Kassa", touches: [tooltip] });
    expect(clickOn(row, tooltip)).not.toHaveBeenCalled();
  });

  it("opens the account when the selection is elsewhere on the page", () => {
    stubSelection({ text: "Kassa", touches: [otherRow], covers: [otherRow] });
    expect(clickOn(row)).toHaveBeenCalledWith(HREF);
  });

  it("treats a whitespace-only selection as a plain click", () => {
    stubSelection({ text: "\n\t ", touches: [row] });
    expect(clickOn(row)).toHaveBeenCalledWith(HREF);
  });

  it("opens the account in a new tab on a ctrl-, cmd- or shift-click, and stays on the report", () => {
    for (const keys of [
      { ctrlKey: true },
      { metaKey: true },
      { shiftKey: true },
    ]) {
      stubSelection({ text: "" });
      expect(clickOn(row, row, keys)).not.toHaveBeenCalled();
      expect(window.open).toHaveBeenCalledWith(HREF, "_blank", "noopener");
    }
  });

  it("leaves a click on the row's own link to the link, plain or modified", () => {
    // The browser opens a modified click on a link in a new tab and Next's
    // Link routes a plain one; the row must not navigate this tab as well.
    const link = {
      closest: (selector: string) => (selector === "a[href]" ? link : null),
    } as unknown as Element;
    for (const keys of [{}, { ctrlKey: true }]) {
      stubSelection({ text: "" });
      expect(clickOn(row, link, keys)).not.toHaveBeenCalled();
      expect(window.open).not.toHaveBeenCalled();
    }
  });
});

// The report components' source, read with Vite's parser: TypeScript 7 has no compiler API.
const REPORTS = import.meta.dirname;
type AstNode = { type: string; start: number; end: number };
const reportComponents = fs
  .readdirSync(REPORTS, { recursive: true, encoding: "utf8" })
  .filter((file) => file.endsWith(".tsx") && !file.endsWith(".test.tsx"))
  .map((file) => {
    const source = fs.readFileSync(path.join(REPORTS, file), "utf8");
    const { program, errors } = parseSync(file, source, { lang: "tsx" });
    expect(errors).toEqual([]);
    return { file, source, program: program as unknown as AstNode };
  });

/** Every JSX attribute called `name` in the report components: its value and the function declaration around it. */
function attributes(
  name: string,
): { file: string; component: string; value: string }[] {
  const found: { file: string; component: string; value: string }[] = [];
  for (const { file, source, program } of reportComponents) {
    const text = (node: AstNode) =>
      source.slice(node.start, node.end).replace(/\s+/g, "");
    const visit = (node: AstNode, component: string) => {
      const { id, name: attribute, value } = node as any;
      const within =
        node.type === "FunctionDeclaration" && id ? id.name : component;
      if (node.type === "JSXAttribute" && value && text(attribute) === name) {
        found.push({ file, component: within, value: text(value) });
      }
      for (const child of Object.values(node).flat()) {
        if (child && typeof child === "object" && "type" in child) {
          visit(child as AstNode, within);
        }
      }
    };
    visit(program, "(anonymous)");
  }
  return found;
}

describe("report components drill into an account only through accountDrilldownClick", () => {
  /** Every onClick in the report components that reaches the account drill-down, by enclosing component. */
  const clicks = attributes("onClick").filter((c) =>
    c.value.includes("drilldown"),
  );
  const components = [...new Set(clicks.map((c) => c.component))];

  it("finds the drill-down of every report with clickable accounts", () => {
    expect(components).toEqual(
      expect.arrayContaining([
        "TrialBalanceSimplifiedRow",
        "TrialBalanceDetailedRow",
        "ResultatrapportView",
        "BalansrapportSectionRows",
        "ReportSectionTable",
      ]),
    );
  });

  it("never navigates straight from a click", () => {
    const unguarded = clicks.filter(
      (c) =>
        /\bdrilldown\.navigate\(/.test(c.value) ||
        !c.value.includes("accountDrilldownClick(drilldown,"),
    );
    expect(unguarded).toEqual([]);
  });

  it("gives every drill-down row a real link to the account", () => {
    // A row without one cannot be opened in a new tab or window from the
    // context menu (crm#1279).
    const withLink = new Set(
      attributes("href")
        .filter((a) => a.value.includes("drilldown.href("))
        .map((a) => a.component),
    );
    expect(components.filter((c) => !withLink.has(c))).toEqual([]);
  });
});
