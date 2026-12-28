// @vitest-environment jsdom
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactNode } from "react";
import { renderToString } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { refKeys } from "@/lib/reference-data/keys";
import { PALETTE_STORAGE_KEY } from "@/lib/theme/palettes";
import type { CompanySettings } from "@/types";
import { PaletteProvider, usePalette } from "./PaletteProvider";
import { ReferenceDataSeed } from "./ReferenceDataSeed";

// Accounted has no tests for its providers; the cases pin what each decides itself.

afterEach(cleanup);

describe("PaletteProvider", () => {
  const root = document.documentElement;
  function Picker() {
    const { palette, setPalette } = usePalette();
    return (
      <button type="button" onClick={() => setPalette("forest")}>
        {palette}
      </button>
    );
  }
  const show = () =>
    render(
      <PaletteProvider>
        <Picker />
      </PaletteProvider>,
    );
  const shown = () => screen.getByRole("button").textContent;
  /** What the browser runs from the document, before React. */
  const runInitScript = () => {
    const html = renderToString(<PaletteProvider>{null}</PaletteProvider>);
    const script = html.match(/<script>([\s\S]*?)<\/script>/)?.[1] ?? "";
    new Function(script)();
  };

  beforeEach(() => {
    window.localStorage.clear();
    delete root.dataset.palette;
  });

  it("sets the stored palette before React, the default for none or an unknown one", () => {
    runInitScript();
    expect(root.dataset.palette).toBe("neutral");
    window.localStorage.setItem(PALETTE_STORAGE_KEY, "sand");
    runInitScript();
    expect(root.dataset.palette).toBe("sand");
    window.localStorage.setItem(PALETTE_STORAGE_KEY, "crimson");
    runInitScript();
    expect(root.dataset.palette).toBe("neutral");
  });

  it("applies and keeps a chosen palette", () => {
    show();
    expect(shown()).toBe("neutral");
    fireEvent.click(screen.getByRole("button"));
    expect(shown()).toBe("forest");
    expect(root.dataset.palette).toBe("forest");
    expect(window.localStorage.getItem(PALETTE_STORAGE_KEY)).toBe("forest");
  });

  it("applies the palette even when the browser refuses to store it", () => {
    const refuse = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("blocked");
      });
    show();
    fireEvent.click(screen.getByRole("button"));
    refuse.mockRestore();
    expect(shown()).toBe("forest");
  });

  it("follows a palette chosen in another tab, and only that key", () => {
    show();
    const store = (key: string | null, newValue: string | null) =>
      act(() => {
        window.dispatchEvent(new StorageEvent("storage", { key, newValue }));
      });
    store(PALETTE_STORAGE_KEY, "indigo");
    expect(shown()).toBe("indigo");
    store("something-else", "sand");
    expect(shown()).toBe("indigo");
    store(null, null);
    expect(shown()).toBe("neutral");
  });

  it("refuses to be read outside its provider", () => {
    const quiet = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => render(<Picker />)).toThrow(
      "usePalette must be used within PaletteProvider",
    );
    quiet.mockRestore();
  });
});

describe("ReferenceDataSeed", () => {
  const settings = (name: string) =>
    ({ company_name: name }) as CompanySettings;
  const seen: unknown[] = [];

  function Reader({ load }: { load: () => Promise<CompanySettings | null> }) {
    const { data } = useQuery({
      queryKey: refKeys.companySettings("c1") as readonly unknown[],
      queryFn: load,
      staleTime: 60_000,
      retry: false,
    });
    seen.push(data);
    return null;
  }
  const mount = (client: QueryClient, seed: ReactNode) =>
    render(<QueryClientProvider client={client}>{seed}</QueryClientProvider>);

  beforeEach(() => {
    seen.length = 0;
  });

  it("shows the seed on the first render and refetches behind it", async () => {
    const load = vi.fn(async () => settings("Färsk AB"));
    mount(
      new QueryClient(),
      <ReferenceDataSeed companyId="c1" settings={settings("Sådd AB")}>
        <Reader load={load} />
      </ReferenceDataSeed>,
    );
    expect(seen[0]).toEqual({ company_name: "Sådd AB" });
    await waitFor(() =>
      expect(seen.at(-1)).toEqual({ company_name: "Färsk AB" }),
    );
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("seeds a missing row as null and a failed read not at all", async () => {
    const pending = () => new Promise<never>(() => {});
    for (const [seed, first] of [
      [null, null],
      [undefined, undefined],
    ] as const) {
      seen.length = 0;
      mount(
        new QueryClient(),
        <ReferenceDataSeed companyId="c1" settings={seed}>
          <Reader load={pending} />
        </ReferenceDataSeed>,
      );
      expect(seen[0]).toBe(first);
      cleanup();
    }
  });

  it("never replaces what the cache already holds", () => {
    const client = new QueryClient();
    client.setQueryData(
      refKeys.companySettings("c1") as readonly unknown[],
      settings("Redan läst AB"),
    );
    const load = vi.fn(async () => settings("Oväntad"));
    mount(
      client,
      <ReferenceDataSeed companyId="c1" settings={settings("Sådd AB")}>
        <Reader load={load} />
      </ReferenceDataSeed>,
    );
    expect(seen[0]).toEqual({ company_name: "Redan läst AB" });
    expect(load).not.toHaveBeenCalled();
  });

  it("seeds only the company it is given", () => {
    mount(
      new QueryClient(),
      <ReferenceDataSeed companyId="c2" settings={settings("Annan AB")}>
        <Reader load={() => new Promise<never>(() => {})} />
      </ReferenceDataSeed>,
    );
    expect(seen[0]).toBeUndefined();
  });
});
