// @vitest-environment jsdom
import { createHash } from "node:crypto";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { VerifiedSigning } from "@/lib/signing/verify";
import sv from "@/messages/sv.json";
import { VerifyPage } from "./VerifyPage";

/** corporate.web.05 (no Accounted test renders this page): the file is hashed here and only its SHA-256 is sent, and what each answer shows. */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/lib/branding/brand-context", () => ({
  useBranding: () => ({ appName: "Fortknox" }),
}));
vi.mock("@/components/standalone/StandalonePage", () => ({
  StandalonePage: (p: { children: React.ReactNode }) => (
    <main>{p.children}</main>
  ),
  StandaloneHeading: (p: { title: string; sub: string }) => (
    <header>
      <h1>{p.title}</h1>
      <p>{p.sub}</p>
    </header>
  ),
}));

const t = sv.verify_page;
const CONTENT = "%PDF-1.7 signerad";
const SHA256 = createHash("sha256").update(CONTENT).digest("hex");
const SIGNING: VerifiedSigning = {
  match: "signed_copy",
  title: "Styrelseprotokoll",
  company_name: "Exempel Bolaget AB",
  completed_at: "2026-10-02T08:30:00Z",
  signers: [
    {
      name: "Anna Andersson",
      role_label: "Ordförande",
      signed_at: "2026-10-01T08:00:00Z",
    },
    {
      name: "Carl Cederlund",
      role_label: null,
      signed_at: "2026-10-02T08:30:00Z",
    },
  ],
};

const answer = (body: unknown, status = 200) =>
  apiFetch.mockResolvedValue(new Response(JSON.stringify(body), { status }));
const pdf = (size?: number) => {
  const file = new File([CONTENT], "protokoll.pdf", {
    type: "application/pdf",
  });
  // jsdom's File may lack arrayBuffer, and a file over the limit need not hold its bytes.
  Object.defineProperty(file, "arrayBuffer", {
    value: async () => new TextEncoder().encode(CONTENT),
  });
  if (size !== undefined) Object.defineProperty(file, "size", { value: size });
  return file;
};
const choose = (file: File) => {
  render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      <VerifyPage />
    </IntlProvider>,
  );
  fireEvent.change(
    screen.getByLabelText(t.choose_file, { selector: "input" }),
    { target: { files: [file] } },
  );
};

beforeEach(() => {
  apiFetch.mockReset();
});
afterEach(cleanup);

describe("VerifyPage", () => {
  it("sends only the file's SHA-256 and shows who signed the copy, as what and when", async () => {
    answer({ data: { found: true, ...SIGNING } });
    choose(pdf());

    expect(await screen.findByText(t.found_title)).toBeTruthy();
    expect(apiFetch.mock.calls).toEqual([
      [
        "/verifiera",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sha256: SHA256 }),
        },
      ],
    ]);
    expect(
      screen.getByText(
        "Styrelseprotokoll för Exempel Bolaget AB, signerat av alla 2 oktober 2026 kl. 10:30.",
      ),
    ).toBeTruthy();
    expect(
      screen.getAllByRole("listitem").map((row) => row.textContent),
    ).toEqual([
      "Anna Andersson, OrdförandeBankID 1 oktober 2026 kl. 10:00",
      "Carl CederlundBankID 2 oktober 2026 kl. 10:30",
    ]);
    expect(screen.getByText(SHA256)).toBeTruthy();
    expect(screen.queryByText(t.found_original_body)).toBeNull();
  });

  it("says when the file is the original that was signed", async () => {
    answer({ data: { found: true, ...SIGNING, match: "original" } });
    choose(pdf());

    expect(await screen.findByText(t.found_original_title)).toBeTruthy();
    expect(screen.getByText(t.found_original_body)).toBeTruthy();
    expect(screen.queryByText(t.found_title)).toBeNull();
  });

  it("names the file no signing was found for, with its checksum", async () => {
    answer({ data: { found: false } });
    choose(pdf());

    expect(await screen.findByText(t.not_found_title)).toBeTruthy();
    expect(
      screen.getByText(
        /^protokoll\.pdf matchar inget dokument som signerats i Fortknox\./,
      ),
    ).toBeTruthy();
    expect(screen.getByText(SHA256)).toBeTruthy();
  });

  it("refuses a file over 25 MB without asking, and takes one of exactly 25 MB", async () => {
    choose(pdf(25 * 1024 * 1024 + 1));
    expect(await screen.findByText(t.error_too_large)).toBeTruthy();
    expect(apiFetch).not.toHaveBeenCalled();
    cleanup();

    answer({ data: { found: false } });
    choose(pdf(25 * 1024 * 1024));
    expect(await screen.findByText(t.not_found_title)).toBeTruthy();
  });

  it("tells a rate limit from a check that failed", async () => {
    answer({ error: { code: "RATE_LIMITED" } }, 429);
    choose(pdf());
    expect(await screen.findByText(t.error_rate_limited)).toBeTruthy();
    cleanup();

    answer({ error: { code: "INTERNAL" } }, 500);
    choose(pdf());
    expect(await screen.findByText(t.error_failed)).toBeTruthy();
    cleanup();

    apiFetch.mockRejectedValue(new TypeError("Failed to fetch"));
    choose(pdf());
    expect(await screen.findByText(t.error_failed)).toBeTruthy();
  });

  it("holds the button while the check runs", async () => {
    let finish = (_: Response) => {};
    apiFetch.mockReturnValue(
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
    );
    choose(pdf());
    const button = screen.getByRole("button") as HTMLButtonElement;
    await waitFor(() => expect(apiFetch).toHaveBeenCalled());
    expect(button.disabled).toBe(true);

    finish(new Response(JSON.stringify({ data: { found: false } })));
    await screen.findByText(t.not_found_title);
    expect(button.disabled).toBe(false);
  });
});
