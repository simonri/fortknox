// @vitest-environment jsdom
/**
 * CustomerCombobox (parties.web.02): Accounted had no component test. These pin the picker's value contract
 * (the selected name shows until the user types, picking fires onChange with the id, the none row clears) and
 * the empty-state create affordance.
 */
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import type { SearchableCustomer } from "@/lib/customers/search";
import sv from "@/messages/sv.json";
import CustomerCombobox from "./CustomerCombobox";

const CUSTOMERS: SearchableCustomer[] = [
  { id: "c1", name: "Anna Andersson", customer_number: "1001" },
  { id: "c2", name: "Bertil Bygg AB", customer_number: "1002" },
];

// jsdom has no layout: the highlighted row's scrollIntoView is a no-op here.
beforeAll(() => {
  Element.prototype.scrollIntoView = () => {};
});

afterEach(cleanup);

function renderPicker(
  props: Partial<
    React.ComponentProps<typeof CustomerCombobox<SearchableCustomer>>
  > = {},
) {
  const onChange = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv}>
      <CustomerCombobox
        value=""
        customers={CUSTOMERS}
        onChange={onChange}
        {...props}
      />
    </IntlProvider>,
  );
  return { onChange, input: screen.getByRole("combobox") as HTMLInputElement };
}

describe("CustomerCombobox", () => {
  it("shows the selected customer's name and the Swedish placeholder", () => {
    const { input } = renderPicker({ value: "c2" });
    expect(input.value).toBe("Bertil Bygg AB");
    expect(input.placeholder).toBe("Sök kund");
  });

  it("filters as the user types and picks the clicked row", () => {
    const { input, onChange } = renderPicker();
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "bertil" } });
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(1);
    fireEvent.mouseDown(options[0]);
    expect(onChange).toHaveBeenCalledWith("c2");
  });

  it("selects the highlighted row on Enter only after the user has navigated", () => {
    const { input, onChange } = renderPicker();
    fireEvent.focus(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.focus(input);
    fireEvent.keyDown(input, { key: "ArrowDown" });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onChange).toHaveBeenCalledWith("c2");
  });

  it("clears the selection through the none row", () => {
    const { input, onChange } = renderPicker({
      value: "c1",
      noneLabel: "Ingen kund",
    });
    fireEvent.focus(input);
    fireEvent.mouseDown(screen.getByRole("option", { name: "Ingen kund" }));
    expect(onChange).toHaveBeenCalledWith("");
  });

  it("offers to create the searched-for customer when nothing matches", () => {
    const onCreateCustomer = vi.fn();
    const { input } = renderPicker({ onCreateCustomer });
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "  Cesar  " } });
    expect(screen.getByText("Ingen kund matchar")).toBeTruthy();
    fireEvent.mouseDown(screen.getByText('Skapa kund "Cesar"'));
    expect(onCreateCustomer).toHaveBeenCalledWith("Cesar");
  });

  it("says the list is loading instead of empty while it is fetched", () => {
    const { input } = renderPicker({ customers: [], loading: true });
    fireEvent.focus(input);
    expect(screen.getByText("Hämtar kunder ...")).toBeTruthy();
  });
});
