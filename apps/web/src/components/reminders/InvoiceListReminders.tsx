"use client";

// Port of Accounted's src/components/reminders/InvoiceListReminders.tsx (invoicing.web.10). The browser's supabase-js read of
// notice_dismissals is the Fortknox-only route GET /reminders/offer-dismissal.

import { Button } from "@fortknox/ui/components/button";
import { useCallback, useEffect, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import {
  errorLocale,
  fetchReminderSummary,
} from "@/components/reminders/reminders-client";
import { useCompany } from "@/contexts/CompanyContext";
import { useBranding } from "@/lib/branding/brand-context";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { REMINDERS_SENDING_ENABLED } from "@/lib/invoices/reminders-enabled";
import type { ReminderSummary } from "@/lib/reminders/overview";
import { TURN_ON_OFFER_NOTICE_ID, turnOnEntry } from "@/lib/reminders/turn-on";

/** Whether this user dismissed the offer for this company (POST /notices/dismiss, the agent module's route). */
async function offerDismissed(): Promise<boolean> {
  try {
    const response = await apiFetch("/reminders/offer-dismissal");
    if (!response.ok) return false;
    const body = (await response.json()) as { data?: { dismissed?: boolean } };
    return body.data?.dismissed === true;
  } catch {
    // Unreadable counts as not dismissed: the offer is quiet and can be dismissed again.
    return false;
  }
}

interface ListRemindersState {
  companyId: string;
  overview: ReminderSummary | null;
  dismissed: boolean;
}

/**
 * The invoice list's way to reminders (accounted#104, phase 3): the summary
 * (the switches and the offer's count, never the pick list) read once, after
 * the list has loaded, and only while REMINDERS_SENDING_ENABLED is on, so the
 * list does no extra work while the feature is dark. It decides the offer
 * (off, an overdue invoice the sheet could offer, not dismissed by this user
 * for this company) or the quiet status control (on), and holds the sheet
 * both open; only the sheet reads the pick list.
 */
export function useInvoiceListReminders(active: boolean) {
  const locale = errorLocale(useLocale());
  const { company } = useCompany();
  const companyId = company?.id ?? null;
  const [state, setState] = useState<ListRemindersState | null>(null);
  const [sheetOpen, setSheetOpen] = useState(false);
  const current = companyId && state?.companyId === companyId ? state : null;
  const read =
    REMINDERS_SENDING_ENABLED &&
    active &&
    companyId !== null &&
    current === null;

  useEffect(() => {
    if (!read || !companyId) return;
    let cancelled = false;
    void (async () => {
      const result = await fetchReminderSummary(locale);
      // Without an overview the list offers nothing and carries on as before.
      const overview = result.ok ? result.data : null;
      const dismissed =
        turnOnEntry(overview) === "offer" ? await offerDismissed() : false;
      if (!cancelled) setState({ companyId, overview, dismissed });
    })();
    return () => {
      cancelled = true;
    };
  }, [read, companyId, locale]);

  const dismiss = useCallback(() => {
    setState((previous) =>
      previous ? { ...previous, dismissed: true } : previous,
    );
    void apiFetch("/notices/dismiss", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ notice_id: TURN_ON_OFFER_NOTICE_ID }),
    }).catch(() => {
      // Optimistic on purpose: a lost write only shows the offer again on the next visit.
    });
  }, []);

  const onChanged = useCallback(
    (overview: ReminderSummary) =>
      setState((previous) =>
        companyId
          ? { companyId, overview, dismissed: previous?.dismissed ?? false }
          : previous,
      ),
    [companyId],
  );

  const entry = current ? turnOnEntry(current.overview) : null;
  return {
    entry,
    offerShown: entry === "offer" && current?.dismissed === false,
    offerCount: current?.overview?.offerableCount ?? 0,
    dismiss,
    openSheet: () => setSheetOpen(true),
    sheet: { open: sheetOpen, onOpenChange: setSheetOpen, onChanged },
  };
}

/** The offer above the list: inline and dismissable, never in front of the page. */
export function RemindersOfferRow({
  count,
  onOpen,
  onDismiss,
}: {
  count: number;
  onOpen: () => void;
  onDismiss: () => void;
}) {
  const t = useTranslations("reminders_setup");
  const { appName } = useBranding();
  return (
    <section
      aria-label={t("kicker")}
      className="flex flex-col gap-3 rounded-lg px-4 py-3 sm:flex-row sm:items-center sm:justify-between bg-control shadow-raised"
    >
      <p className="min-w-0 text-[13px]">{t("offer", { count, appName })}</p>
      <div className="flex shrink-0 items-center gap-2">
        <Button variant="outline" onClick={onOpen}>
          {t("offer_action")}
        </Button>
        <Button variant="ghost" onClick={onDismiss}>
          {t("offer_dismiss")}
        </Button>
      </div>
    </section>
  );
}
