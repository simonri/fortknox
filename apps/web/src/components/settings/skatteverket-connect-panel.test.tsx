// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, expect, it, vi } from "vitest";
import sv from "@/messages/sv.json";

/** Fortknox-only case (skatteverket.web.01): the settings panel mounts the ombud hook and appoints through it. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));
vi.mock("@/components/ui/viewer-lock", () => ({
  useViewerLock: () => ({ canWrite: true, lockedTitle: undefined }),
}));
vi.mock("@/contexts/CompanyContext", () => ({ useCapability: () => true }));

import { SkatteverketConnectPanel } from "./SkatteverketConnectPanel";

const BASE = "/extensions/ext/skatteverket";
const LINK = "https://www.skatteverket.se/ombud/link";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it("appoints from the panel, checks on return and shows the new state", async () => {
  let appointed = false;
  const roles = { lasombud: "granted", moms_ombud: "granted" };
  apiFetch.mockImplementation(async (path: string) => {
    const answers: Record<string, unknown> = {
      [`${BASE}/system-connection`]: {
        available: true,
        appointment: appointed
          ? { state: "appointed", roles, predatesOptIn: false }
          : { state: "none", predatesOptIn: false },
      },
      [`${BASE}/system-connection/deeplink`]: { data: { djuplank: LINK } },
      [`${BASE}/system-connection/verify`]: {
        data: {
          connection: {
            status: "verified",
            lasombud_status: "granted",
            moms_ombud_status: "granted",
          },
        },
      },
      [`${BASE}/status`]: { connected: false },
    };
    return new Response(JSON.stringify(answers[path]));
  });
  const tab = { opener: null, location: { href: "" }, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);

  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <SkatteverketConnectPanel title="Skatteverket" />
    </IntlProvider>,
  );
  await screen.findByText("Inte utsett än");
  fireEvent.click(
    screen.getByRole("button", { name: /Utse Fortknox som ombud/ }),
  );
  await waitFor(() => expect(tab.location.href).toBe(LINK));

  appointed = true;
  fireEvent(document, new Event("visibilitychange"));
  await screen.findByText("Klart");
});
