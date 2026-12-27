// @vitest-environment jsdom
// Fortknox: Accounted has no test of the rail. These cover the steps' marks, their sub lines and which can be picked.
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { StepRail, type StepRailStep } from "./StepRail";

const STEPS: StepRailStep[] = [
  { key: "a", label: "Kontroll", state: "done", sub: "klart" },
  {
    key: "b",
    label: "Dispositioner",
    state: "current",
    sub: "3 fel",
    warn: true,
  },
  { key: "c", label: "Verkställ", state: "upcoming" },
];
const step = (label: string) =>
  screen.getByText(label).closest("button") as HTMLButtonElement;

afterEach(cleanup);

describe("StepRail", () => {
  it("checks the done step, numbers the others and marks the current one", () => {
    render(<StepRail steps={STEPS} ariaLabel="Steg" onSelect={() => {}} />);
    expect(screen.getByRole("navigation", { name: "Steg" })).toBeTruthy();
    expect(step("Kontroll").querySelector("svg")).toBeTruthy();
    expect(step("Kontroll").textContent).toBe("Kontrollklart");
    expect(step("Dispositioner").textContent).toBe("2Dispositioner3 fel");
    expect(step("Verkställ").textContent).toBe("3Verkställ");
    expect(step("Dispositioner").getAttribute("aria-current")).toBe("step");
    expect(step("Kontroll").getAttribute("aria-current")).toBeNull();
    expect(screen.getByText("3 fel").className).toContain("text-attn");
    expect(screen.getByText("klart").className).not.toContain("text-attn");
  });

  it("selects any step, or only those canSelect allows", () => {
    const onSelect = vi.fn();
    const { rerender } = render(
      <StepRail steps={STEPS} ariaLabel="Steg" onSelect={onSelect} />,
    );
    fireEvent.click(step("Verkställ"));
    expect(onSelect).toHaveBeenLastCalledWith("c");
    rerender(
      <StepRail
        steps={STEPS}
        ariaLabel="Steg"
        onSelect={onSelect}
        canSelect={(_s, i) => i < 1}
      />,
    );
    expect(step("Kontroll").disabled).toBe(false);
    expect(step("Verkställ").disabled).toBe(true);
  });

  it("is inert without a handler", () => {
    render(<StepRail steps={STEPS} ariaLabel="Steg" />);
    expect(step("Kontroll").disabled).toBe(true);
  });
});
