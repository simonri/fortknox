// @vitest-environment jsdom
import { TooltipProvider } from "@fortknox/ui/components/info-tooltip";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it } from "vitest";
import type { ImportNotice } from "@/lib/import/notices";
import sv from "@/messages/sv.json";
import { ImportNotices } from "./ImportNotices";

// ImportNotices has no Accounted test of its own (the account mapping step's covers its first sentence). These cases
// pin which notice is the sentence, which ones fold and which stand behind the info button.

afterEach(cleanup);

const notice = (
  severity: ImportNotice["severity"],
  text: string,
): ImportNotice => ({ code: "legacy", severity, params: { text } });

function renderNotices(notices: ImportNotice[]) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <TooltipProvider>
        <ImportNotices notices={notices} />
      </TooltipProvider>
    </IntlProvider>,
  );
}

describe("ImportNotices", () => {
  it("renders nothing when there is nothing to say", () => {
    expect(renderNotices([]).container.innerHTML).toBe("");
  });

  it("says the first action and folds the other actions and the notices", () => {
    renderNotices([
      notice("notice", "En anmärkning"),
      notice("action", "Första åtgärden"),
      notice("action", "Andra åtgärden"),
    ]);
    expect(screen.getByText("Första åtgärden")).toBeTruthy();
    expect(screen.queryByText("Andra åtgärden")).toBeNull();
    expect(screen.queryByText("En anmärkning")).toBeNull();

    fireEvent.click(
      screen.getByRole("button", { name: "Visa 2 anmärkningar" }),
    );
    expect(
      screen.getAllByRole("listitem").map((item) => item.textContent),
    ).toEqual(["Andra åtgärden", "En anmärkning"]);

    fireEvent.click(screen.getByRole("button", { name: "Dölj anmärkningar" }));
    expect(screen.queryByText("Andra åtgärden")).toBeNull();
  });

  it("keeps an info behind its button, with nothing folded", () => {
    renderNotices([notice("info", "Bara information")]);
    expect(screen.getByText("Vad som hände")).toBeTruthy();
    expect(screen.queryByText("Bara information")).toBeNull();
    expect(screen.queryByRole("button", { name: /Visa/ })).toBeNull();
  });
});
