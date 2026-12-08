// Accounted has no tests of tests/markup-text.ts; these pin the contract the component tests rely on.
import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { markupText, markupTexts } from "./markup-text";

describe("markupTexts", () => {
  it("reads every text piece in order, whitespace collapsed, empty pieces left out", () => {
    expect(
      markupTexts(
        'lead<div class="a">  Kund \n AB </div><span></span><p>Faktura <b>F-1</b></p>tail',
      ),
    ).toEqual(["lead", "Kund AB", "Faktura", "F-1", "tail"]);
  });

  it("keeps a '<' that React rendered as an entity inside the text", () => {
    const html = renderToString(createElement("p", null, "1 < 2"));
    expect(markupTexts(html)).toEqual(["1 &lt; 2"]);
  });

  it("is empty for markup with no text", () => {
    expect(markupTexts("<div><br/></div>")).toEqual([]);
  });
});

describe("markupText", () => {
  it("joins the pieces with a space by default, or the separator asked for", () => {
    const html = "<ul><li>Ett</li><li>Två</li></ul>";
    expect(markupText(html)).toBe("Ett Två");
    expect(markupText(html, " | ")).toBe("Ett | Två");
  });
});
