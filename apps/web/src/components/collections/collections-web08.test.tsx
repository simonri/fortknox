// @vitest-environment jsdom
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  type AnchorHTMLAttributes,
  type ReactElement,
  type ReactNode,
  type SelectHTMLAttributes,
  useState,
} from "react";
import { IntlProvider } from "use-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ActivationStepper } from "@/components/collections/ActivationStepper";
import { BankCheckResult } from "@/components/collections/BankCheckResult";
import { BulkHandoverDialog } from "@/components/collections/BulkHandoverDialog";
import { useCaseWords } from "@/components/collections/case-client";
import type { CollectionsSettingsData } from "@/components/collections/collections-client";
import { bankCheckState } from "@/lib/collections/handover-dialog";
import type { BankCheckView } from "@/lib/collections/invoice-collection";
import {
  bankCandidate,
  bankView,
  readinessView,
} from "@/lib/collections/readiness-fixtures";
import sv from "@/messages/sv.json";

/**
 * Fortknox-only cases (Accounted had no test that renders these invoicing.web.08 components): what the activation
 * sends and in which order, what the bank check shows and asks, and which invoices the bulk handover sends.
 */

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/extensions/api-fetch", () => ({ apiFetch }));
vi.mock("@/components/auth/HrefLink", () => ({
  Link: ({ children, ...rest }: AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a {...rest}>{children}</a>
  ),
}));
const bankSync = vi.hoisted(() => ({
  hasBankSync: true,
  isBusy: false,
  syncAll: vi.fn(async () => {}),
}));
vi.mock("@/components/transactions/BankSyncNowButton", () => ({
  useBankSync: () => bankSync,
}));
// The kit's SettingsSelect is a Radix select, which jsdom cannot open: driven as the native select whose props it takes.
vi.mock("@/components/settings/SettingsRows", async (importOriginal) => ({
  ...(await importOriginal<
    typeof import("@/components/settings/SettingsRows")
  >()),
  SettingsSelect: (
    props: SelectHTMLAttributes<HTMLSelectElement> & { children: ReactNode },
  ) => <select {...props} />,
}));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function show(ui: ReactElement) {
  return render(
    <IntlProvider locale="sv" messages={sv} timeZone="Europe/Stockholm">
      {ui}
    </IntlProvider>,
  );
}

const sent = () =>
  apiFetch.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([path, init]) => ({ path, body: JSON.parse(init.body) }));

beforeEach(() => {
  apiFetch.mockReset();
  bankSync.hasBankSync = true;
  bankSync.syncAll.mockClear();
});
afterEach(cleanup);

describe("ActivationStepper", () => {
  const t = sv.settings_collections;
  const data = {
    availability: {
      displayName: "Acme Inkasso",
      ladderEnabled: true,
      markUrl: null,
    },
    connection: null,
    provider: {
      profile: {
        displayName: "Acme Inkasso",
        termsUrl: "https://acme.example/villkor",
        termsVersion: "v3",
        dpaUrl: null,
        dpaVersion: "d1",
        termsSummarySv: null,
        feeSummarySv: null,
      },
    },
    activation: {
      company: {
        name: "Test AB",
        orgNumber: "5560125790",
        addressLine1: "Storgatan 1",
        addressLine2: null,
        postalCode: "111 22",
        city: "Stockholm",
        email: "a@b.se",
        phone: null,
        vatRegistered: false,
        vatNumber: null,
      },
      payoutOptions: [
        {
          cashAccountId: "acc-1",
          kind: "bankgiro",
          number: "50501055",
          ledgerAccount: "1930",
          accountName: "Företagskonto",
        },
        {
          cashAccountId: "acc-2",
          kind: "plusgiro",
          number: "477224",
          ledgerAccount: "1940",
          accountName: null,
        },
      ],
      defaultPayoutCashAccountId: "acc-2",
    },
    canManage: true,
  } as unknown as CollectionsSettingsData;
  const submit = () =>
    screen.getByRole("button", { name: t.submit }) as HTMLButtonElement;
  const consent = () => {
    for (const box of screen.getAllByRole("checkbox")) fireEvent.click(box);
  };
  const answerKyc = () => {
    fireEvent.change(screen.getByLabelText(t.kyc_business), {
      target: { value: "Bygg" },
    });
    for (const question of [t.kyc_abroad, t.kyc_pep, t.kyc_sanctions])
      fireEvent.change(screen.getByLabelText(question), {
        target: { value: "no" },
      });
  };

  it("sends nothing before both consents, and marks each question nobody answered", () => {
    show(<ActivationStepper data={data} onChanged={vi.fn()} />);
    expect(submit().disabled).toBe(true);
    consent();
    expect(submit().disabled).toBe(false);
    fireEvent.click(submit());
    expect(screen.getAllByText(t.error_answer_required)).toHaveLength(3);
    expect(screen.getAllByText(t.error_required)).toHaveLength(1);
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it("sends the consent, then the application with the preselected payout and the default rules", async () => {
    apiFetch.mockImplementation(async () => json({ data: {} }));
    const onChanged = vi.fn();
    show(<ActivationStepper data={data} onChanged={onChanged} />);
    consent();
    answerKyc();
    fireEvent.click(submit());
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce());
    expect(sent()).toEqual([
      {
        path: "/settings/collections/consent",
        body: {
          termsVersion: "v3",
          dpaVersion: "d1",
          acceptTerms: true,
          acceptDataSharing: true,
        },
      },
      {
        path: "/settings/collections/onboarding",
        body: {
          company: expect.objectContaining({
            name: "Test AB",
            payout: { cashAccountId: "acc-2", kind: "plusgiro" },
          }),
          kyc: expect.objectContaining({
            businessDescription: "Bygg",
            pep: false,
            pepDescription: null,
          }),
          rules: expect.objectContaining({
            minimumAmount: 100,
            defaultStartStep: "reminder",
            ladderMode: "staged",
          }),
        },
      },
    ]);
  });

  it("shows a refused field where it is made and does not ask for the consent again on the retry", async () => {
    apiFetch.mockImplementation(async (path: string) =>
      path.endsWith("/onboarding")
        ? json(
            {
              type: "validation_error",
              errors: [{ field: "company.city", message: "too_long" }],
            },
            400,
          )
        : json({ data: {} }),
    );
    const onChanged = vi.fn();
    show(<ActivationStepper data={data} onChanged={onChanged} />);
    consent();
    answerKyc();
    fireEvent.click(submit());
    expect(await screen.findByText(t.error_too_long)).toBeTruthy();
    expect(onChanged).not.toHaveBeenCalled();
    fireEvent.click(submit());
    await waitFor(() => expect(sent()).toHaveLength(3));
    expect(sent().map((c) => c.path.split("/").at(-1))).toEqual([
      "consent",
      "onboarding",
      "onboarding",
    ]);
  });
});

describe("BankCheckResult", () => {
  const t = sv.collections;
  function Check({
    bank,
    onSynced = () => {},
  }: {
    bank: BankCheckView;
    onSynced?: () => void;
  }) {
    const { tp } = useCaseWords("Acme Inkasso");
    const [dismissed, setDismissed] = useState<string[]>([]);
    const [attested, setAttested] = useState(false);
    return (
      <BankCheckResult
        bank={bank}
        state={bankCheckState(bank, dismissed)}
        dismissed={dismissed}
        onToggleDismissed={(id) =>
          setDismissed((d) =>
            d.includes(id) ? d.filter((x) => x !== id) : [...d, id],
          )
        }
        attested={attested}
        onAttestedChange={setAttested}
        onSynced={onSynced}
        tp={tp}
      />
    );
  }

  it("lists the rows that may be the payment until each is marked as something else", () => {
    show(
      <Check
        bank={bankView({
          outcome: "candidates",
          candidates: [bankCandidate("t1")],
        })}
      />,
    );
    expect(screen.getByText(/en obokad inbetalning/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: t.bank_check_dismiss }));
    expect(
      screen.queryByText(/^Det finns .* betalning av den här fakturan/),
    ).toBeNull();
    expect(screen.getByText(t.bank_check_dismissed)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: t.bank_check_undo }));
    expect(screen.getByText(/en obokad inbetalning/)).toBeTruthy();
  });

  it("asks for the attestation when no bank is connected, and links to the bank settings", () => {
    show(
      <Check
        bank={bankView({
          outcome: "no_bank",
          freshness: "no_bank",
          lastSyncedAt: null,
          accounts: [],
        })}
      />,
    );
    expect(screen.getByText(t.bank_check_no_bank)).toBeTruthy();
    expect(screen.getByText(t.bank_check_connect).getAttribute("href")).toBe(
      "/settings/banking",
    );
    const box = screen.getByRole("checkbox");
    fireEvent.click(box);
    expect(box.getAttribute("aria-checked")).toBe("true");
  });

  it("syncs a stale bank from here and reads the check again", async () => {
    const onSynced = vi.fn();
    const account = {
      name: "Företagskonto",
      ledgerAccount: "1930",
      syncedAt: null,
      fresh: false,
      connected: true,
    };
    show(
      <Check
        bank={bankView({
          outcome: "stale",
          freshness: "stale",
          accounts: [account],
        })}
        onSynced={onSynced}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: t.bank_check_sync_now }),
    );
    await waitFor(() => expect(onSynced).toHaveBeenCalledOnce());
    expect(bankSync.syncAll).toHaveBeenCalledOnce();
  });
});

describe("BulkHandoverDialog", () => {
  const t = sv.collections;
  const invoice = (id: string, invoiceNumber: string) => ({
    id,
    invoiceNumber,
    customerName: "Kund AB",
    currency: "SEK",
  });
  const invoices = [
    invoice("a", "1041"),
    invoice("b", "1042"),
    invoice("c", "1043"),
  ];
  const dialog = (onDone = vi.fn()) => (
    <BulkHandoverDialog
      open
      onOpenChange={vi.fn()}
      invoices={invoices}
      displayName="Acme Inkasso"
      sandbox={false}
      onDone={onDone}
    />
  );
  function respond(answers: Record<string, () => Response>) {
    apiFetch.mockImplementation(
      async (path: string, init?: { method?: string }) => {
        const id = path.split("/")[2] ?? "";
        if (init?.method === "POST")
          return (
            answers[id]?.() ?? json({ data: { case: null, registered: true } })
          );
        const held = bankView({
          outcome: "candidates",
          candidates: [bankCandidate("t1")],
        });
        return json({
          data: {
            readiness:
              id === "c" ? readinessView({ bankCheck: held }) : readinessView(),
          },
        });
      },
    );
  }

  it("sends the ticked invoices one by one, never the one that may be paid, and reports each", async () => {
    respond({
      b: () =>
        json(
          {
            error: {
              code: "X",
              message: "Kundens adress saknas.",
              message_en: "",
            },
          },
          409,
        ),
    });
    const onDone = vi.fn();
    show(dialog(onDone));
    const send = await screen.findByRole("button", {
      name: "Skicka 2 fakturor",
    });
    await waitFor(() =>
      expect((send as HTMLButtonElement).disabled).toBe(false),
    );
    expect(
      screen.getByText("Skicka 2 förfallna fakturor till Acme Inkasso?"),
    ).toBeTruthy();
    expect(
      screen.getByText(/En inbetalning i banken kan vara betalning/),
    ).toBeTruthy();
    expect(screen.getByText(t.bulk_open_invoice).getAttribute("href")).toBe(
      "/invoices/c",
    );
    fireEvent.click(send);
    expect(
      await screen.findByText(
        "En faktura skickades till Acme Inkasso. En skickades inte.",
      ),
    ).toBeTruthy();
    expect(sent().map((c) => c.path)).toEqual([
      "/invoices/a/collection",
      "/invoices/b/collection",
    ]);
    expect(screen.getByText(/^Skickades inte: /)).toBeTruthy();
    expect(onDone).toHaveBeenCalledOnce();
  });

  it("leaves out an invoice the person unticked", async () => {
    respond({});
    show(dialog());
    await screen.findByRole("button", { name: "Skicka 2 fakturor" });
    await waitFor(() =>
      expect(screen.getAllByRole("checkbox")).toHaveLength(2),
    );
    fireEvent.click(screen.getAllByRole("checkbox")[0] as HTMLElement);
    fireEvent.click(screen.getByRole("button", { name: "Skicka en faktura" }));
    await waitFor(() =>
      expect(sent().map((c) => c.path)).toEqual(["/invoices/b/collection"]),
    );
  });
});
