// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createBrowserHistory,
  createRootRoute,
  createRouter,
  RouterProvider,
} from "@tanstack/react-router";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { Suspense } from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getSettingsPanel } from "@/lib/extensions/settings-panel-registry";
import sv from "@/messages/sv.json";
import type {
  CloudFileState,
  CloudProviderStatus,
  CloudSchedule,
} from "../types";

// Accounted has no test of the card; these pin what it sends, shows and says.

const state = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  toast: vi.fn(),
  canWrite: true,
}));

vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch: state.apiFetch }));
vi.mock("@fortknox/ui/hooks/use-toast", () => ({
  useToast: () => ({ toast: state.toast }),
}));
vi.mock("@/lib/hooks/use-can-write", () => ({
  useCanWrite: () => ({ canWrite: state.canWrite }),
}));

const API = "/extensions/ext/cloud-backup";
const NOW = new Date("2026-07-12T12:30:00.000Z");

const provider = (
  over: Partial<CloudProviderStatus> = {},
): CloudProviderStatus => ({
  provider: "google_drive",
  configured: true,
  connected: true,
  needs_reauth: false,
  reauth_reason: null,
  account_email: "anna@bolaget.se",
  connected_at: "2026-07-12T09:00:00.000Z",
  last_sync: null,
  schedule: null,
  ...over,
});
const dropbox = (over: Partial<CloudProviderStatus> = {}) =>
  provider({
    provider: "dropbox",
    connected: false,
    account_email: null,
    connected_at: null,
    ...over,
  });
const schedule = (over: Partial<CloudSchedule> = {}): CloudSchedule => ({
  enabled: true,
  // The winter hour of 05:00: read as UTC in July it would say 06:00.
  hour_utc: 4,
  hour_local: 5,
  last_auto_sync_at: null,
  last_auto_sync_status: null,
  last_auto_sync_error: null,
  ...over,
});
const file = (over: Partial<CloudFileState> = {}): CloudFileState => ({
  kind: "period",
  file_id: "f1",
  file_name: "Arkiv 2026.zip",
  size_bytes: 1,
  fingerprint: "x",
  sha256: "abc",
  included_documents: true,
  uploaded_at: "2026-07-12T03:05:00.000Z",
  ...over,
});
const lastSync = (at = "2026-07-12T03:05:00.000Z") => ({
  at,
  folder_id: "folder-1",
  files: [file(), file({ kind: "readme", file_name: "LÄSMIG.txt" })],
  total_size_bytes: 3 * 1024 * 1024,
});

let providers: CloudProviderStatus[] = [];
let answers: Record<string, { body: unknown; status?: number }[]> = {};

const calls = (path: string) =>
  state.apiFetch.mock.calls.filter(([url]) =>
    (url as string).startsWith(`${API}${path}`),
  );
const sent = (path: string) =>
  calls(path).map(([url, init]) => ({
    url: url as string,
    method: init.method,
    body: init.body && JSON.parse(init.body),
  }));
const text = () => (document.body.textContent ?? "").replace(/\s/g, " ");
const button = (name: string) =>
  screen.getByRole<HTMLButtonElement>("button", { name });
const settle = () => act(() => vi.advanceTimersByTimeAsync(1));
const click = async (element: HTMLElement) => {
  fireEvent.click(element);
  await settle();
};

beforeEach(() => {
  vi.useFakeTimers({ now: NOW });
  vi.stubGlobal("scrollTo", vi.fn());
  Element.prototype.scrollIntoView = vi.fn();
  state.apiFetch.mockReset();
  state.toast.mockReset();
  state.canWrite = true;
  providers = [provider(), dropbox()];
  answers = {};
  state.apiFetch.mockImplementation(async (url: string) => {
    const path = url.slice(API.length).split("?")[0];
    if (path === "/status") answers[path] = [{ body: { data: { providers } } }];
    const { body, status = 200 } = answers[path]?.shift() ?? { body: {} };
    return new Response(JSON.stringify(body), { status });
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

async function renderCard(url = "/import?view=export") {
  window.history.replaceState(null, "", url);
  const Card = getSettingsPanel("cloud-backup");
  if (!Card) throw new Error("no cloud-backup panel");
  const queryClient = new QueryClient();
  const router = createRouter({
    routeTree: createRootRoute({
      component: () => (
        <QueryClientProvider client={queryClient}>
          <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
            <Suspense>
              <Card />
            </Suspense>
          </IntlProvider>
        </QueryClientProvider>
      ),
      notFoundComponent: () => null,
    }),
    history: createBrowserHistory(),
  });
  render(<RouterProvider router={router} />);
  await act(() => router.load());
  await act(async () => {
    await vi.dynamicImportSettled();
  });
  await settle();
  return router;
}

describe("CloudBackupCard", () => {
  describe("a destination's row", () => {
    it("shows the account of a connected one and what the grant covers on one that is not", async () => {
      await renderCard();
      expect(text()).toContain("anna@bolaget.se");
      expect(text()).toContain("får en egen appmapp");
      expect(screen.getByRole("group", { name: "Google Drive" })).toBeTruthy();
      expect(screen.queryByRole("group", { name: "Dropbox" })).toBeNull();
      expect(text()).toContain("Senaste synkAldrig");
      expect(text()).toContain(
        "Kopian i Google Drive / Dropbox är en extra säkerhetskopia.",
      );
    });

    it("offers nothing on one the deployment has no credentials for, and leaves it out of the legal note", async () => {
      providers = [
        provider(),
        dropbox({ configured: false, connected: true, needs_reauth: true }),
      ];
      await renderCard();
      expect(text()).toContain(
        "Dropbox är inte konfigurerat i den här miljön.",
      );
      expect(screen.queryByRole("group", { name: "Dropbox" })).toBeNull();
      expect(screen.queryByText("Koppla om Dropbox")).toBeNull();
      expect(text()).toContain("Kopian i Google Drive är en extra");
    });

    it("starts the consent at the provider and goes to the URL it answers", async () => {
      answers["/connect"] = [
        { body: { url: `${window.location.origin}/import#consent` } },
      ];
      await renderCard("/import");
      await click(button("Koppla Dropbox"));
      expect(sent("/connect")).toEqual([
        {
          url: `${API}/connect?provider=dropbox`,
          method: "POST",
          body: undefined,
        },
      ]);
      expect(window.location.hash).toBe("#consent");
    });

    it("says why a connect could not start and offers it again", async () => {
      answers["/connect"] = [
        { body: { error: "Något gick fel hos Dropbox" }, status: 500 },
      ];
      await renderCard();
      await click(button("Koppla Dropbox"));
      expect(state.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Kunde inte koppla Dropbox",
          variant: "destructive",
        }),
      );
      expect(button("Koppla Dropbox").disabled).toBe(false);
    });

    it("disconnects one destination and reads the status again", async () => {
      await renderCard();
      const before = calls("/status").length;
      await click(button("Koppla bort"));
      expect(sent("/disconnect")).toEqual([
        {
          url: `${API}/disconnect?provider=google_drive`,
          method: "POST",
          body: undefined,
        },
      ]);
      expect(state.toast).toHaveBeenCalledWith({
        title: "Google Drive bortkopplat",
      });
      expect(calls("/status").length).toBe(before + 1);
    });

    it("locks every write for a read-only member", async () => {
      state.canWrite = false;
      providers = [
        provider({ schedule: schedule(), needs_reauth: true }),
        dropbox(),
      ];
      await renderCard();
      for (const name of ["Synka nu", "Koppla bort", "Koppla Dropbox"]) {
        expect(button(name).disabled).toBe(true);
      }
      expect(screen.getByRole<HTMLButtonElement>("switch").disabled).toBe(true);
      expect(screen.getByRole<HTMLSelectElement>("combobox").disabled).toBe(
        true,
      );
      expect(screen.queryByText("Koppla om Google Drive")).toBeNull();
      expect(text()).toContain("har gått ut eller återkallats");
    });
  });

  describe("the last sync", () => {
    const link = () =>
      within(screen.getByRole("group", { name: "Google Drive" }))
        .getByRole("link")
        .getAttribute("href");

    it("counts the archives without the readme and links to the folder", async () => {
      providers = [provider({ last_sync: lastSync() })];
      await renderCard();
      expect(text()).toContain("3.0 MB · 1 arkivfil · Verifierad");
      expect(link()).toBe("https://drive.google.com/drive/folders/folder-1");
      expect(text()).not.toContain("utan underlagsfiler");
    });

    it("prefers the record's own link, and says when an archive has no documents", async () => {
      const sync = lastSync();
      sync.files[0].included_documents = false;
      sync.files[0].sha256 = "";
      providers = [
        provider({
          last_sync: { ...sync, web_view_link: "https://drive.example/x" },
        }),
      ];
      await renderCard();
      expect(link()).toBe("https://drive.example/x");
      expect(text()).toContain("Senaste kopian togs utan underlagsfiler");
      expect(text()).not.toContain("Verifierad");
    });

    it("links a legacy record to its single file", async () => {
      providers = [
        provider({
          last_sync: {
            at: "2026-07-12T03:05:00.000Z",
            folder_id: "folder-1",
            file_id: "zip-1",
            file_size_bytes: 1024 * 1024,
          },
        }),
      ];
      await renderCard();
      expect(link()).toBe("https://drive.google.com/file/d/zip-1/view");
      expect(text()).toContain("1.0 MB");
      expect(text()).not.toContain("arkivfil");
    });
  });

  describe("the attention sentence", () => {
    it("names every destination to reconnect once, and reconnects the first", async () => {
      providers = [
        provider({ needs_reauth: true, reauth_reason: "token_revoked" }),
        dropbox({
          connected: true,
          needs_reauth: true,
          reauth_reason: "missing_scope",
        }),
      ];
      answers["/connect"] = [
        { body: { url: `${window.location.origin}/import#consent` } },
      ];
      await renderCard("/import");
      expect(text()).toContain(
        "Åtkomsten till ditt Google Drive / Dropbox-konto har gått ut",
      );
      await click(button("Koppla om Google Drive"));
      expect(sent("/connect")[0].url).toBe(
        `${API}/connect?provider=google_drive`,
      );
    });

    it("tells to tick the storage box when that alone is missing", async () => {
      providers = [
        provider({ needs_reauth: true, reauth_reason: "missing_scope" }),
      ];
      await renderCard();
      expect(text()).toContain("kryssa i rutan för Google Drive.");
    });

    it("warns when automatic backup has saved nothing for two days", async () => {
      providers = [
        provider({
          schedule: schedule(),
          last_sync: lastSync("2026-07-09T03:05:00.000Z"),
        }),
      ];
      await renderCard();
      expect(text()).toMatch(
        /till Google Drive har inte sparat någon säkerhetskopia sedan 2026-07-09/,
      );
    });

    it("warns without a date when it never saved one, and not with automatic backup off", async () => {
      const connected_at = "2026-07-01T09:00:00.000Z";
      providers = [
        provider({ connected_at, schedule: schedule() }),
        dropbox({
          connected: true,
          connected_at,
          schedule: schedule({ enabled: false }),
        }),
      ];
      await renderCard();
      expect(text()).toContain(
        "till Google Drive har inte sparat någon säkerhetskopia ännu.",
      );
    });

    it("lets a reconnect explain the stale backup", async () => {
      providers = [
        provider({
          needs_reauth: true,
          schedule: schedule(),
          connected_at: "2026-07-01T09:00:00.000Z",
        }),
      ];
      await renderCard();
      expect(text()).toContain("har gått ut eller återkallats");
      expect(text()).not.toContain("har inte sparat");
    });
  });

  describe("coming back from the provider", () => {
    it("says the first backup is on its way, drops its params and polls the status six times", async () => {
      const router = await renderCard(
        "/import?cloud_backup=connected_first&provider=dropbox&view=export#cloud-backup",
      );
      expect(state.toast).toHaveBeenCalledTimes(1);
      expect(state.toast).toHaveBeenCalledWith({
        title: "Dropbox kopplat",
        description:
          "Daglig säkerhetskopiering är aktiverad. Den första kopian skapas nu i bakgrunden.",
      });
      expect(router.state.location.searchStr).toBe("?view=export");
      expect(window.location.hash).toBe("#cloud-backup");

      const before = calls("/status").length;
      await act(() => vi.advanceTimersByTimeAsync(120_000));
      expect(calls("/status").length).toBe(before + 6);
      expect(state.toast).toHaveBeenCalledTimes(1);
    });

    it("explains an unticked storage box, and reads a missing provider as Google Drive", async () => {
      await renderCard("/import?cloud_backup=error&reason=missing_scope");
      expect(state.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Kunde inte koppla Google Drive",
          description: expect.stringContaining(
            "kontot kopplades inte. Koppla igen och kryssa i rutan",
          ),
          variant: "destructive",
        }),
      );
      expect(window.location.search).toBe("");
    });

    it("shows any other reason as it is", async () => {
      await renderCard(
        "/import?cloud_backup=error&provider=dropbox&reason=state_mismatch",
      );
      expect(state.toast).toHaveBeenCalledWith(
        expect.objectContaining({
          title: "Kunde inte koppla Dropbox",
          description: "state_mismatch",
        }),
      );
    });
  });

  describe("Synka nu", () => {
    const lastToast = () => state.toast.mock.lastCall?.[0];

    it("backs up with documents and says what was uploaded", async () => {
      answers["/sync"] = [
        {
          body: {
            data: {
              ...lastSync(),
              uploaded_count: 2,
              files: [file({ included_documents: false })],
            },
          },
        },
      ];
      await renderCard();
      const before = calls("/status").length;
      await click(button("Synka nu"));
      expect(sent("/sync")).toEqual([
        {
          url: `${API}/sync?provider=google_drive`,
          method: "POST",
          body: { include_documents: true, allow_document_fallback: false },
        },
      ]);
      expect(lastToast()).toEqual({
        title: "Uppladdad till Google Drive",
        description: "2 filer uppdaterade (3.0 MB) · utan underlag",
      });
      expect(calls("/status").length).toBe(before + 1);
    });

    it("says so when nothing had changed", async () => {
      answers["/sync"] = [
        { body: { data: { ...lastSync(), uploaded_count: 0 } } },
      ];
      await renderCard();
      await click(button("Synka nu"));
      expect(lastToast().title).toBe("Redan uppdaterad");
    });

    const tooLarge = {
      body: {
        error: "archive_too_large",
        size_bytes: 612 * 1024 * 1024,
        size_limit_bytes: 500 * 1024 * 1024,
      },
      status: 413,
    };

    it("asks before it leaves the documents out of an archive over the limit", async () => {
      answers["/sync"] = [
        tooLarge,
        { body: { data: { ...lastSync(), uploaded_count: 1 } } },
      ];
      await renderCard();
      await click(button("Synka nu"));
      expect(text()).toContain("612 MB, över gränsen på 500 MB");
      expect(calls("/sync")).toHaveLength(1);
      await click(button("Synka utan underlag"));
      expect(sent("/sync")[1].body).toEqual({
        include_documents: true,
        allow_document_fallback: true,
      });
    });

    it("does not sync again when the offer is declined", async () => {
      answers["/sync"] = [tooLarge];
      await renderCard();
      await click(button("Synka nu"));
      await click(button("Avbryt"));
      expect(calls("/sync")).toHaveLength(1);
      expect(state.toast).not.toHaveBeenCalled();
    });

    it("says when a run is already at it", async () => {
      answers["/sync"] = [{ body: { error: "sync_in_progress" }, status: 409 }];
      await renderCard();
      await click(button("Synka nu"));
      expect(lastToast()).toEqual({
        title: "Synkningen misslyckades",
        description:
          "En synkronisering till Google Drive pågår redan. Försök igen om en stund.",
        variant: "destructive",
      });
    });

    it("turns to the reconnect sentence when the grant is dead", async () => {
      answers["/sync"] = [
        {
          body: { error: "needs_reauth", reauth_reason: "token_revoked" },
          status: 400,
        },
      ];
      await renderCard();
      providers = [
        provider({ needs_reauth: true, reauth_reason: "token_revoked" }),
      ];
      await click(button("Synka nu"));
      expect(lastToast().description).toContain(
        "Åtkomsten till ditt Google Drive-konto har gått ut",
      );
      expect(button("Koppla om Google Drive")).toBeTruthy();
    });
  });

  describe("the schedule", () => {
    it("saves the switch with the hour it shows", async () => {
      providers = [provider({ schedule: schedule({ enabled: false }) })];
      await renderCard();
      expect(screen.queryByRole("combobox")).toBeNull();
      await click(screen.getByRole("switch"));
      expect(sent("/schedule")).toEqual([
        {
          url: `${API}/schedule?provider=google_drive`,
          method: "PUT",
          body: { enabled: true, hour_local: 5 },
        },
      ]);
    });

    it("saves a new hour", async () => {
      providers = [provider({ schedule: schedule() })];
      await renderCard();
      const hour = screen.getByRole("combobox");
      expect(hour.textContent).toBe("05:00");
      fireEvent.keyDown(hour, { key: "Enter" });
      await settle();
      expect(screen.getAllByRole("option")).toHaveLength(24);
      fireEvent.keyDown(screen.getByRole("option", { name: "22:00" }), {
        key: "Enter",
      });
      await settle();
      expect(sent("/schedule")[0].body).toEqual({
        enabled: true,
        hour_local: 22,
      });
    });

    it("reads a legacy record's UTC hour through the browser's clock", async () => {
      const legacy = schedule({ hour_utc: 7 });
      delete legacy.hour_local;
      providers = [provider({ schedule: legacy })];
      await renderCard();
      const local = new Date(NOW);
      local.setUTCHours(7, 0, 0, 0);
      expect(screen.getByRole("combobox").textContent).toBe(
        `${String(local.getHours()).padStart(2, "0")}:00`,
      );
    });

    it("says how the last automatic run went, and why it failed", async () => {
      const failed = {
        last_auto_sync_at: "2026-07-12T03:05:00.000Z",
        last_auto_sync_status: "error" as const,
        last_auto_sync_error: "quota exceeded",
      };
      providers = [
        provider({ schedule: schedule(failed) }),
        dropbox({
          connected: true,
          connected_at: "2026-07-12T09:00:00.000Z",
          needs_reauth: true,
          schedule: schedule(failed),
        }),
      ];
      await renderCard();
      const row = (name: string) =>
        screen.getByRole("group", { name }).textContent;
      expect(row("Google Drive")).toContain("misslyckades (quota exceeded)");
      expect(row("Dropbox")).toContain("misslyckades (kräver omkoppling)");
    });
  });
});
