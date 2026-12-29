// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";
import { FullArchiveDialog } from "./FullArchiveDialog";

// Accounted has no component test for this dialog; the cases pin which archive it asks for and Fortknox's signed link.

const state = vi.hoisted(() => ({ apiFetch: vi.fn(), download: vi.fn() }));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@/lib/api-base-url", () => ({
  apiUrl: (path: string) => `https://api.example${path}`,
}));
vi.mock("@/lib/browser/download-file", () => ({
  startBrowserDownload: state.download,
}));
vi.mock("@/contexts/CompanyContext", () => ({
  useCompany: () => ({ company: { id: "c1" } }),
}));
vi.mock("@/lib/hooks/use-format", () => ({
  useFormat: () => ({ formatDateLong: (iso: string) => iso.slice(0, 10) }),
}));
vi.mock("@/components/common/FiscalYearSelector", () => ({
  FiscalYearSelector: ({ onChange }: { onChange: (id: string) => void }) => (
    <button type="button" onClick={() => onChange("p1")}>
      Välj år
    </button>
  ),
}));

const answer = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status });
const estimate = {
  total_bytes: 3 * 1024 * 1024,
  document_bytes: 2 * 1024 * 1024,
  document_count: 7,
};
const LINK = "/reports/archive-download?target=t&token=s";
const refused = {
  error: {
    code: "FORBIDDEN",
    message: "Du saknar behörighet",
    message_en: "No access",
  },
};

let estimates: () => Response;
let links: () => Response;

beforeEach(() => {
  window.localStorage.clear();
  estimates = () => answer({ data: estimate });
  links = () => answer({ data: { url: LINK } });
  state.apiFetch.mockImplementation(async (path: string) =>
    path === "/reports/archive-download" ? links() : estimates(),
  );
});
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const copy = sv.import;
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const button = () =>
  screen.getByRole<HTMLButtonElement>("button", {
    name: copy.archive_download_button,
  });
const asked = () => state.apiFetch.mock.calls.map(([path]) => path);

function open(props: Partial<Parameters<typeof FullArchiveDialog>[0]> = {}) {
  const onOpenChange = vi.fn();
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <FullArchiveDialog open onOpenChange={onOpenChange} {...props} />
    </IntlProvider>,
  );
  return onOpenChange;
}

describe("FullArchiveDialog", () => {
  it("shows the size with and without the documents", async () => {
    open();
    await waitFor(() => expect(text()).toContain("3.0 MB"));
    expect(text()).toContain("7 ");
    fireEvent.click(screen.getByRole("switch"));
    await waitFor(() => expect(text()).toContain("1.0 MB"));
    expect(asked()).toEqual([
      "/reports/full-archive?scope=all&estimate=1",
      "/reports/full-archive?scope=all&include_documents=false&estimate=1",
    ]);
  });

  it("hands the browser a signed link to the chosen archive and remembers the day", async () => {
    const onOpenChange = open();
    fireEvent.click(button());
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const [, init] = state.apiFetch.mock.calls.find(
      ([path]) => path === "/reports/archive-download",
    ) as [string, { method: string; body: string }];
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      url: "/reports/full-archive?scope=all",
    });
    expect(state.download.mock.calls).toEqual([[`https://api.example${LINK}`]]);
    expect(
      window.localStorage.getItem("Accounted:last-backup-download:c1"),
    ).toBeTruthy();
  });

  it("waits for the year when one year is asked for", async () => {
    open();
    fireEvent.click(
      screen.getByRole("tab", { name: copy.archive_scope_period }),
    );
    expect(button().disabled).toBe(true);
    fireEvent.click(screen.getByText("Välj år"));
    await waitFor(() => expect(button().disabled).toBe(false));
    expect(asked()).toContain(
      "/reports/full-archive?scope=period&period_id=p1&estimate=1",
    );
  });

  it("says why the archive is refused and offers no download", async () => {
    estimates = () => answer(refused, 403);
    open();
    await waitFor(() => expect(button().disabled).toBe(true));
    expect(text()).toContain("behörighet");
  });

  it("stays open with the reason when the link is refused", async () => {
    links = () => answer(refused, 403);
    const onOpenChange = open();
    fireEvent.click(button());
    await waitFor(() => expect(text()).toContain("behörighet"));
    expect(state.download).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(
      window.localStorage.getItem("Accounted:last-backup-download:c1"),
    ).toBeNull();
  });

  it("asks for the retained source in migration-reset mode", async () => {
    open({ mode: "migration-reset-source", companyId: "c9" });
    expect(text()).toContain(sv.settings_company.reset_archive_download_title);
    expect(screen.queryByRole("tab")).toBeNull();
    fireEvent.click(button());
    await waitFor(() => expect(state.download).toHaveBeenCalled());
    expect(asked()[0]).toBe("/company/c9/migration-reset/archive?estimate=1");
    expect(
      window.localStorage.getItem(
        "Accounted:last-backup-download:migration-reset:c9",
      ),
    ).toBeTruthy();
  });
});
