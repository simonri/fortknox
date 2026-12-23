"use client";

// Port of Accounted's src/app/(public)/invoice-action/[token]/page.tsx (at the f55bc8614 pin by invoicing.delta.02):
// outside the app shell and reachable signed out. Fortknox: Accounted renders it on the server over loadReminderAnswer
// and resolveBrandForCompany; here GET /invoices/reminders/action answers both, and the texts of the customer's
// language are loaded with it. The form is components/invoice-action/InvoiceActionForm.tsx.

import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";
import { createTranslator, useTranslations } from "use-intl";
import { AuthPageSkeleton } from "@/components/auth/AuthPageSkeleton";
import {
  AnsweredCard,
  InvoiceActionForm,
  type InvoiceActionTexts,
} from "@/components/invoice-action/InvoiceActionForm";
import {
  StandaloneFacts,
  StandaloneFrom,
  StandaloneHeading,
  StandaloneMessage,
  StandalonePage,
  StandaloneSmall,
} from "@/components/standalone/StandalonePage";
import { loadMessages } from "@/i18n/request";
import { getBranding } from "@/lib/branding/service";
import { formatCurrencyForCustomer } from "@/lib/email/invoice-templates";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { REMINDER_ANSWER_NOTE_MAX } from "@/lib/reminders/answer-limits";
import { firstSentence } from "@/lib/settings/first-sentence";
import { formatDate } from "@/lib/utils";
import type sv from "@/messages/sv.json";
import type { InvoiceStatus, ReminderResponseType } from "@/types";

/**
 * The customer's answer to a reminder: the link in every reminder mail. It
 * shows what is left to pay today and lets the customer say "Jag har
 * betalat" or "Något stämmer inte", with a short note if they like. Either
 * answer stops further reminders of the invoice, and the company sees it on
 * the invoice.
 *
 * Worded in the customer's language (customers.language), like the mail,
 * not in the visitor's app locale: the texts come from messages/<lang>.json,
 * namespace invoice_action, through a translator for that language. A link
 * that leads nowhere is answered in the visitor's own locale.
 */

export const Route = createFileRoute("/invoice-action/$token")({
  component: InvoiceActionPage,
  pendingComponent: AuthPageSkeleton,
});

type Messages = typeof sv;
type Brand = { appName: string; logoUrl: string | null };

/** ReminderAnswerView (src/lib/reminders/answer.ts), as api.invoices.reminder_answer returns it. */
interface ReminderAnswerView {
  language: "sv" | "en";
  companyName: string;
  customerName: string | null;
  invoiceNumber: string | null;
  invoiceDate: string;
  dueDate: string;
  currency: string;
  amount: number;
  paid: number;
  remaining: number;
  closedAs: Extract<
    InvoiceStatus,
    "credited" | "cancelled" | "written_off"
  > | null;
  reminderLevel: number;
  alreadyResponded: boolean;
  previousResponse: ReminderResponseType | null;
  interestAmount: number;
  interestRate: number;
  interestDays: number | null;
  reminderFee: number;
  reminderFeeCurrency: string;
  totalDue: number;
  feeDueSeparately: number;
}

async function loadAnswer(token: string) {
  const res = await apiFetch(
    `/invoices/reminders/action?token=${encodeURIComponent(token)}`,
  );
  if (res.status === 404 || res.status === 400) return null;
  if (!res.ok) throw new Error(`reminder answer page: ${res.status}`);
  const { view, brand } = (await res.json()) as {
    view: ReminderAnswerView;
    brand: Brand | null;
  };
  const messages = await loadMessages(view.language);
  return { view, brand, messages: messages as unknown as Messages };
}

type LoadedAnswer = NonNullable<Awaited<ReturnType<typeof loadAnswer>>>;

function InvoiceActionPage() {
  const { token } = Route.useParams();
  const t = useTranslations("invoice_action");
  const query = useQuery({
    queryKey: ["reminder-answer", token],
    queryFn: () => loadAnswer(token),
    // The form holds the visitor's answer; a refetch would swap the page under it.
    staleTime: Number.POSITIVE_INFINITY,
    retry: false,
  });

  if (query.isPending) return <AuthPageSkeleton />;
  if (!query.data) {
    const { first, rest } = firstSentence(
      query.isError ? t("error_default") : t("error_link_invalid"),
    );
    // A heading carries no full stop; the rest of the sentence pair is the line under it.
    return (
      <StandaloneMessage
        title={first.replace(/\.$/, "")}
        body={rest ?? undefined}
      />
    );
  }
  return <ReminderAnswerPage token={token} {...query.data} />;
}

function ReminderAnswerPage({
  token,
  view,
  brand,
  messages,
}: LoadedAnswer & { token: string }) {
  const lang = view.language;
  const t = createTranslator({
    locale: lang,
    messages,
    namespace: "invoice_action",
  });
  const tSigning = createTranslator({
    locale: lang,
    messages,
    namespace: "signing_page",
  });
  const company = view.companyName || t("sender_fallback");
  const money = (amount: number, currency: string) =>
    formatCurrencyForCustomer(amount, currency, lang);

  const texts: InvoiceActionTexts = {
    question: t("question"),
    questionHelp: t("question_help", { company }),
    paidOption: t("paid_option"),
    paidHelp: t("paid_help"),
    disputedOption: t("disputed_option"),
    disputedHelp: t("disputed_help"),
    notePaid: t("note_paid"),
    noteDisputed: t("note_disputed"),
    send: t("send"),
    thanks: t("thanks"),
    thanksBody: t("thanks_body", { company }),
    answeredPaid: t("answered_paid"),
    answeredDisputed: t("answered_disputed"),
    invoiceLabel: t("invoice_label"),
    errors: {
      LINK_INVALID: t("error_link_invalid"),
      NOTE_TOO_LONG: t("error_note_too_long", {
        max: REMINDER_ANSWER_NOTE_MAX,
      }),
      default: t("error_default"),
    },
  };

  const hasLegacyCharges = view.interestAmount > 0 || view.reminderFee > 0;
  // A credited, cancelled or written-off invoice is settled without being
  // paid: no amounts, no answer form, and a sentence that does not say paid.
  const settled =
    view.closedAs !== null || (view.remaining <= 0 && !hasLegacyCharges);
  const settledText =
    view.closedAs === "credited"
      ? t("settled_credited", { company })
      : view.closedAs
        ? t("settled_closed", { company })
        : t("settled", { company });
  const toPay = hasLegacyCharges ? view.totalDue : view.remaining;
  const toPayText =
    money(toPay, view.currency) +
    (view.feeDueSeparately > 0
      ? ` + ${money(view.feeDueSeparately, view.reminderFeeCurrency)}`
      : "");
  const interestLabel =
    view.interestRate > 0 && view.interestDays != null
      ? t("interest_detail", {
          rate: (view.interestRate * 100).toLocaleString(
            lang === "en" ? "en-GB" : "sv-SE",
            { maximumFractionDigits: 2 },
          ),
          days: view.interestDays,
        })
      : t("interest");

  const via = brand?.logoUrl ? (
    <img src={brand.logoUrl} alt={brand.appName} className="h-5 w-auto" />
  ) : (
    tSigning("via", { platform: brand?.appName ?? getBranding().appName })
  );

  const facts = (
    <>
      <StandaloneFacts
        className="mt-5"
        rows={[
          view.customerName
            ? { label: t("to").replace(/:$/, ""), value: view.customerName }
            : null,
          { label: t("invoice_date"), value: formatDate(view.invoiceDate) },
          { label: t("due_date"), value: formatDate(view.dueDate) },
          !settled && view.paid > 0
            ? { label: t("amount"), value: money(view.amount, view.currency) }
            : null,
          !settled && view.paid > 0
            ? { label: t("paid"), value: money(view.paid, view.currency) }
            : null,
          !settled && view.interestAmount > 0
            ? {
                label: interestLabel,
                value: money(view.interestAmount, view.currency),
              }
            : null,
          !settled && view.reminderFee > 0
            ? {
                label: t("fee"),
                value: money(view.reminderFee, view.reminderFeeCurrency),
              }
            : null,
          !settled && (view.paid > 0 || hasLegacyCharges)
            ? {
                label: (
                  <span className="font-medium text-strong">{t("to_pay")}</span>
                ),
                value: (
                  <span className="font-medium text-strong">{toPayText}</span>
                ),
              }
            : null,
        ]}
      />
      {settled && <p className="mt-4 text-sm text-foreground">{settledText}</p>}
      {!settled && view.feeDueSeparately > 0 && (
        <p className="mt-2 text-xs text-muted-foreground">
          {t("fee_separately")}
        </p>
      )}
    </>
  );

  return (
    <StandalonePage width="link" brand={false}>
      <StandaloneFrom name={company} via={via} />
      <StandaloneHeading
        className="mt-5"
        eyebrow={t("heading_company", { company })}
        title={t("invoice", { number: view.invoiceNumber ?? "" })}
      />
      {!settled && (
        <>
          <p
            className="mt-2 font-display text-2xl tabular-nums text-strong"
            data-ph-mask=""
          >
            {toPayText}
          </p>
          <p className="text-xs text-muted-foreground">{t("to_pay")}</p>
        </>
      )}

      {view.alreadyResponded ? (
        <AnsweredCard
          texts={texts}
          response={view.previousResponse}
          invoiceNumber={view.invoiceNumber}
        />
      ) : settled ? (
        facts
      ) : (
        <InvoiceActionForm
          token={token}
          texts={texts}
          invoiceNumber={view.invoiceNumber}
        >
          {facts}
        </InvoiceActionForm>
      )}

      {!view.closedAs && (
        <StandaloneSmall>{t("payment_delay", { company })}</StandaloneSmall>
      )}
    </StandalonePage>
  );
}
