// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { type ReactNode, useState } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { FormationIssue } from "@/lib/formation/rules";
import sv from "@/messages/sv.json";
import {
  ChoiceGroup,
  FieldIssues,
  NumberField,
  StepSection,
  TextField,
  ToggleChips,
} from "./FormationFields";

/** corporate.web.03 (no Accounted test renders these fields). */

const issues = sv.formation.issues as unknown as Record<string, string>;
const show = (ui: ReactNode) =>
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
const issue = (over: Partial<FormationIssue> = {}): FormationIssue => ({
  step: "company",
  field: "names.0",
  code: "name_missing",
  severity: "error",
  ...over,
});
afterEach(cleanup);

describe("TextField", () => {
  it("points at its help, and at its issues instead when there are any", () => {
    const { unmount } = show(
      <TextField label="Namn" value="" onChange={() => {}} help="Hjälp" mask />,
    );
    const input = screen.getByLabelText("Namn");
    const described = () =>
      document.getElementById(
        screen.getByLabelText("Namn").getAttribute("aria-describedby") ?? "",
      )?.textContent;
    expect(described()).toBe("Hjälp");
    expect(input.getAttribute("aria-invalid")).toBeNull();
    expect(input.hasAttribute("data-ph-mask")).toBe(true);
    unmount();
    show(
      <TextField
        label="Namn"
        value=""
        onChange={() => {}}
        help="Hjälp"
        issues={[issue()]}
      />,
    );
    expect(described()).toBe(issues.name_missing);
    expect(screen.queryByText("Hjälp")).toBeNull();
    expect(screen.getByLabelText("Namn").getAttribute("aria-invalid")).toBe(
      "true",
    );
  });

  it("is not invalid for a warning", () => {
    show(
      <TextField
        label="Namn"
        value=""
        onChange={() => {}}
        issues={[issue({ code: "name_only_one", severity: "warning" })]}
      />,
    );
    expect(
      screen.getByLabelText("Namn").getAttribute("aria-invalid"),
    ).toBeNull();
    expect(screen.getByText(issues.name_only_one ?? "").className).toContain(
      "text-attn",
    );
  });
});

describe("FieldIssues", () => {
  it("calls a person without a name personen", () => {
    const code = Object.keys(issues).find((k) => issues[k]?.includes("{name}"));
    if (!code) throw new Error("no issue names a person");
    const text = (name: string) => issues[code]?.replace("{name}", name) ?? "";
    show(
      <FieldIssues
        issues={[
          issue({ code, params: { name: "" } }),
          issue({ code, params: { name: "Anna" } }),
        ]}
      />,
    );
    expect(screen.getByText(text(issues.unnamed ?? ""))).toBeTruthy();
    expect(screen.getByText(text("Anna"))).toBeTruthy();
  });
});

describe("NumberField", () => {
  it("shows Swedish digit groups and answers a whole number, or null when emptied", () => {
    const onChange = vi.fn();
    show(<NumberField label="Aktier" value={25000} onChange={onChange} />);
    const input = screen.getByLabelText("Aktier") as HTMLInputElement;
    expect(input.value.replace(/\s/g, " ")).toBe("25 000");
    for (const value of ["1 000 kr", "", "-"])
      fireEvent.change(input, { target: { value } });
    expect(onChange.mock.calls).toEqual([[1000], [null], [null]]);
  });
});

describe("ChoiceGroup", () => {
  function Harness({ initial }: { initial: string | null }) {
    const [value, setValue] = useState(initial);
    return (
      <ChoiceGroup
        label="Period"
        value={value}
        onChange={setValue}
        options={[
          { value: "q", label: "Kvartal" },
          { value: "m", label: "Månad" },
          { value: "y", label: "År" },
        ]}
      />
    );
  }
  const checked = () =>
    screen
      .getAllByRole("radio")
      .filter((r) => r.getAttribute("aria-checked") === "true")
      .map((r) => r.textContent);

  it("lets only the first option take focus before a choice, then the chosen one", () => {
    show(<Harness initial={null} />);
    const tabs = () => screen.getAllByRole("radio").map((r) => r.tabIndex);
    expect(tabs()).toEqual([0, -1, -1]);
    fireEvent.click(screen.getByText("Månad"));
    expect(checked()).toEqual(["Månad"]);
    expect(tabs()).toEqual([-1, 0, -1]);
  });

  it("moves with the arrow keys, round the ends", () => {
    show(<Harness initial="q" />);
    const group = screen.getByRole("radiogroup", { name: "Period" });
    fireEvent.keyDown(group, { key: "ArrowUp" });
    expect(checked()).toEqual(["År"]);
    expect(document.activeElement?.textContent).toBe("År");
    fireEvent.keyDown(group, { key: "ArrowRight" });
    expect(checked()).toEqual(["Kvartal"]);
    fireEvent.keyDown(group, { key: "Enter" });
    expect(checked()).toEqual(["Kvartal"]);
  });
});

describe("ToggleChips and StepSection", () => {
  it("disables only a chip that is off, and heads its section", () => {
    const onToggle = vi.fn();
    show(
      <StepSection title="Roller" help="Flera går bra">
        <ToggleChips
          label="Roller"
          value={["ledamot"]}
          onToggle={onToggle}
          options={[
            { value: "ledamot", label: "Ledamot", disabled: true },
            { value: "vd", label: "VD", disabled: true },
          ]}
        />
      </StepSection>,
    );
    expect(screen.getByRole("heading", { name: "Roller" })).toBeTruthy();
    expect(screen.getByText("Flera går bra")).toBeTruthy();
    const on = screen.getByRole("button", { name: "Ledamot", pressed: true });
    fireEvent.click(on);
    fireEvent.click(screen.getByRole("button", { name: "VD", pressed: false }));
    expect(onToggle.mock.calls).toEqual([["ledamot"]]);
  });
});
