// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ComponentProps, useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { ShiftPremiumRuleDialog } from "@/components/salary/premium-rules/ShiftPremiumRuleDialog";
import {
  emptyPremiumRuleDraft,
  type PremiumRuleDraft,
} from "@/lib/salary/premium-rule-draft";
import sv from "@/messages/sv.json";

/** Fortknox's own cases; Accounted tests the draft model (premium-rule-draft.test.ts) but never renders the dialog. */

const T = sv.premium_rules;
const TODAY = "2026-10-05";

beforeAll(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});
afterEach(cleanup);

function mount(
  initial: Partial<PremiumRuleDraft> = {},
  props: Partial<ComponentProps<typeof ShiftPremiumRuleDialog>> = {},
) {
  const seen = {
    draft: { ...emptyPremiumRuleDraft(TODAY), ...initial },
    onSave: vi.fn(),
    onClose: vi.fn(),
  };
  function Harness() {
    const [draft, setDraft] = useState(seen.draft);
    seen.draft = draft;
    return (
      <ShiftPremiumRuleDialog
        open
        editing={false}
        draft={draft}
        onDraftChange={setDraft}
        employees={[
          { id: "e1", name: "Anna" },
          { id: "e2", name: "Bertil" },
        ]}
        today={TODAY}
        onSave={seen.onSave}
        onClose={seen.onClose}
        {...props}
      />
    );
  }
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <Harness />
    </IntlProvider>,
  );
  return seen;
}

const click = (name: string) =>
  fireEvent.click(screen.getByRole("button", { name }));
const pressed = (name: string) =>
  screen.getByRole("button", { name }).getAttribute("aria-pressed");

describe("ShiftPremiumRuleDialog", () => {
  it("shows the field errors only after a save attempt and refuses to save", () => {
    const seen = mount();
    expect(screen.queryByText(T.error_name)).toBeNull();
    click(T.save);
    expect(screen.getByText(T.error_name)).toBeTruthy();
    expect(screen.getByText(T.error_percent)).toBeTruthy();
    expect(seen.onSave).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText(T.field_name), {
      target: { value: "OB kväll" },
    });
    fireEvent.change(
      screen.getByPlaceholderText(T.amount_placeholder_percent_of_hourly),
      { target: { value: "50" } },
    );
    expect(screen.queryByText(T.error_name)).toBeNull();
    click(T.save);
    expect(seen.onSave).toHaveBeenCalledOnce();
  });

  it("toggles weekdays; Helgdagar is its own kind and a weekday chip ends it as a weekend OB", () => {
    const seen = mount();
    click(T.wd_5);
    expect(seen.draft.day_of_week).toEqual([1, 2, 3, 4]);
    click(T.days_holidays);
    expect(seen.draft.item_type).toBe("ob_holiday");
    expect(pressed(T.wd_1)).toBe("false");
    expect(pressed(T.days_holidays)).toBe("true");
    click(T.wd_6);
    expect(seen.draft.item_type).toBe("ob_weekend");
    expect(seen.draft.day_of_week).toEqual([6]);
  });

  it("leaving a holiday rule saved on every day restores the working week", () => {
    const seen = mount({
      item_type: "ob_holiday",
      day_of_week: [1, 2, 3, 4, 5, 6, 7],
    });
    click(T.days_holidays);
    expect(seen.draft.item_type).toBe("ob_weekend");
    expect(seen.draft.day_of_week).toEqual([1, 2, 3, 4, 5]);
  });

  it("Hela dygnet is an equal start and end, and off asks for the times again", () => {
    const seen = mount();
    const wholeDay = screen.getByRole("switch", { name: T.whole_day });
    fireEvent.click(wholeDay);
    expect([seen.draft.start_time, seen.draft.end_time]).toEqual([
      "00:00",
      "00:00",
    ]);
    fireEvent.click(wholeDay);
    expect([seen.draft.start_time, seen.draft.end_time]).toEqual(["", ""]);
  });

  it("picks named employees", () => {
    const seen = mount({ applies_to_all_employees: false });
    click("Anna");
    click("Bertil");
    click("Anna");
    expect(seen.draft.applies_to_employee_ids).toEqual(["e2"]);
  });

  it("keeps the overlap and the agreement's hourly divisor behind Avancerat, the divisor for percent only", () => {
    mount();
    expect(screen.queryByLabelText(T.field_hourly_divisor)).toBeNull();
    click(T.advanced);
    expect(screen.getByLabelText(T.field_hourly_divisor)).toBeTruthy();
    cleanup();
    mount({ amount_form: "sek_per_hour" }, { advancedOpen: true });
    expect(screen.getByLabelText(T.field_overlap)).toBeTruthy();
    expect(screen.queryByLabelText(T.field_hourly_divisor)).toBeNull();
  });

  it("works an example with the engine's own figure, and shows the server's refusal", () => {
    mount(
      {
        name: "OB kväll",
        amount_form: "sek_per_hour",
        amounts: {
          percent_of_hourly: "",
          monthly_divisor: "",
          sek_per_hour: "27,59",
        },
      },
      { serverError: "Regeln kunde inte sparas." },
    );
    // Three hours from the start of the window at 27,59 kr.
    expect(screen.getByText(/^Exempel: 3 timmar/).textContent).toMatch(
      /18:00 till 21:00 ger 82,77/,
    );
    expect(screen.getByText("Regeln kunde inte sparas.")).toBeTruthy();
  });

  it("does not close while saving", () => {
    const seen = mount({}, { saving: true });
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(seen.onClose).not.toHaveBeenCalled();
  });
});
