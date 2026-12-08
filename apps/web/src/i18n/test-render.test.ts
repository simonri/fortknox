// Accounted has no tests of tests/i18n-render.ts; these pin the contract the English-locale tests rely on.
import { createElement } from "react";
import { useTranslations } from "use-intl";
import { describe, expect, it } from "vitest";
import { renderInLocale, visibleText } from "./test-render";

function Undo({ messageKey = "undo" }: { messageKey?: string }) {
  const t = useTranslations("common");
  return createElement(
    "button",
    { type: "button", "aria-label": t("open_in_new_tab") },
    t(messageKey),
  );
}

describe("renderInLocale", () => {
  it("renders under the catalogue of the locale asked for", () => {
    expect(visibleText(renderInLocale(createElement(Undo), "sv"))).toEqual([
      "Ångra",
      "Öppna i ny flik",
    ]);
    expect(visibleText(renderInLocale(createElement(Undo), "en"))).toEqual([
      "Undo",
      "Open in new tab",
    ]);
  });

  it("throws on a missing key instead of rendering the key path", () => {
    expect(() =>
      renderInLocale(createElement(Undo, { messageKey: "no_such_key" }), "en"),
    ).toThrow();
  });
});

describe("visibleText", () => {
  it("reads text nodes, then placeholder, title, aria-label and alt, decoded and with whitespace collapsed", () => {
    const html =
      '<div title="T &amp; C"><p>  Hej&nbsp;&amp; <b>v&#x27;älkommen</b>\n</p>' +
      '<input placeholder="S&#39;ök" data-x="hidden"/><img alt="Logo &lt;1&gt;" src="x"/>' +
      '<span aria-label="&quot;Stäng&quot;"></span><!-- -->  </div>';
    expect(visibleText(html)).toEqual([
      "Hej &",
      "v'älkommen",
      "T & C",
      "S'ök",
      "Logo <1>",
      '"Stäng"',
    ]);
  });

  it("leaves other entities as they are", () => {
    expect(visibleText("<p>&auml; &#160;</p>")).toEqual(["&auml; &#160;"]);
  });
});
