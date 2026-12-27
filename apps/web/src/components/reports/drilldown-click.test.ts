import type { MouseEvent } from "react";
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
 *
 * Fortknox: the 9 cases of the handler. The 3 that read the report components' source (every drill-down goes through
 * the handler and has its link) come with the views they name: reports.web.04 (lazy-views) and reports.web.08
 * (report-view-shared), which closes the test's row.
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
