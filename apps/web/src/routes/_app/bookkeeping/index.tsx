"use client";

/**
 * Port of Accounted's src/app/(dashboard)/bookkeeping/page.tsx (the verifikat list); its loading.tsx is the route's
 * pendingComponent (BookkeepingLoading below). Fortknox: `fetch('/api/...')` goes through apiFetch (the API path
 * minus `/api`), next/navigation's router and search params are useAppRouter and the router-state
 * useSearchParams, and next/dynamic's lazy dialogs are React.lazy behind a Suspense with the same
 * DialogLoadingSkeleton fallback.
 */

import { PageHeader } from "@fortknox/ui/components/page-header";
import { Skeleton } from "@fortknox/ui/components/skeleton";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute } from "@tanstack/react-router";
import { LayoutTemplate, Plus, Sparkles } from "lucide-react";
import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { useTranslations } from "use-intl";
import { useAgentSheet } from "@/components/agent/AgentSheetProvider";
import type { FormLine } from "@/components/bookkeeping/JournalEntryForm";
import JournalEntryList from "@/components/bookkeeping/JournalEntryList";
import type {
  CopyPrefill,
  SkvLinkPrefill,
} from "@/components/bookkeeping/NewJournalEntryDialog";
import { StartCard } from "@/components/dashboard/StartCard";
import { DialogLoadingSkeleton } from "@/components/ui/dialog-loading-skeleton";
import { SplitButton } from "@/components/ui/split-button";
import { useAssistantAvailable } from "@/contexts/CompanyContext";
import { formatVoucher } from "@/lib/bookkeeping/voucher-series-resolver";
import { getErrorMessage } from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useUiState } from "@/lib/hooks/use-ui-state";
import { UUID_RE } from "@/lib/invariants/uuid";
import { useAppRouter } from "@/lib/navigation/app-router";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import {
  buildSkvPrefillLines,
  type SkvManualPrefill,
  takeSkvManualPrefill,
} from "@/lib/skatteverket/manual-verifikat-prefill";
import { resolveInitialMode } from "@/lib/ui-state/client";
import { cn, formatCurrency, formatDate } from "@/lib/utils";
import type { JournalEntry, JournalEntryLine } from "@/types";

export const Route = createFileRoute("/_app/bookkeeping/")({
  component: BookkeepingPage,
  pendingComponent: BookkeepingLoading,
});

const NewJournalEntryDialog = lazy(
  () => import("@/components/bookkeeping/NewJournalEntryDialog"),
);
const TemplateBookDialog = lazy(
  () => import("@/components/bookkeeping/TemplateBookDialog"),
);

// SplitButton modes for "Nytt verifikat" (concept scene 9). The last-used
// mode persists per user in ui_state.create_mode.bookkeeping.
const CREATE_MODES = ["tomt", "mall", "assistent"] as const;
type CreateMode = (typeof CREATE_MODES)[number];

interface NextVoucher {
  next: number;
  series: string;
}

function BookkeepingPage() {
  const { toast } = useToast();
  const router = useAppRouter();
  const searchParams = useSearchParams();
  const copyFromId = useMemo<string | null>(() => {
    const raw = searchParams.get("copy_from");
    return raw && UUID_RE.test(raw) ? raw : null;
  }, [searchParams]);
  // Deep link from the dashboard "Verifikat utan underlag" card (and the
  // push-notification link): open the list with the saknade-underlag filter
  // already on. Read once on mount: the param stays in the URL (shareable),
  // and later in-page filter changes must not be fought by the URL.
  const [initialShowMissingOnly] = useState(
    () => searchParams.get("missingUnderlag") === "true",
  );
  // Deep link from the bokslut preflight ("Förklara luckan"): scope the list
  // to the räkenskapsår whose voucher gap blocked the bokslut. Read once, as above.
  const [initialGapPeriodId] = useState<string | null>(() => {
    const raw = searchParams.get("gaps");
    return raw && UUID_RE.test(raw) ? raw : null;
  });

  const [refreshKey, setRefreshKey] = useState(0);
  const [showNewEntry, setShowNewEntry] = useState(false);
  const [showTemplateDialog, setShowTemplateDialog] = useState(false);
  const [copyPrefill, setCopyPrefill] = useState<CopyPrefill | null>(null);
  const [isLoadingCopy, setIsLoadingCopy] = useState(false);
  // Set from the skattekonto deep link (skv_tx & co): prefills the Nytt
  // verifikat dialog and makes the created entry auto-link back to the row.
  const [skvLink, setSkvLink] = useState<SkvManualPrefill | null>(null);
  const [nextVoucher, setNextVoucher] = useState<NextVoucher | null>(null);
  const t = useTranslations("bookkeeping");
  const tStart = useTranslations("start_cards");
  const { openAgentSheet } = useAgentSheet();
  const { uiState, loaded: uiStateLoaded } = useUiState();
  // The 'assistent' mode opens the tool-loop runtime (verifikation.draft via
  // /api/agent/invoke), which an OpenAI-compatible or unconfigured deployment
  // cannot run (#2204): drop it from the split button and the pristine cards
  // rather than offer a door into a 503. One list feeds both surfaces, and a
  // persisted last-used 'assistent' falls back to 'tomt' through
  // resolveInitialMode's validity check.
  const assistantAvailable = useAssistantAvailable();
  const createModes: readonly CreateMode[] = assistantAvailable
    ? CREATE_MODES
    : CREATE_MODES.filter((mode) => mode !== "assistent");

  // React to copy_from in URL: switch tab, fetch source entry, then clean URL.
  // useSearchParams keeps this reactive even when navigation happens within the
  // same route (e.g. clicking the Kopiera button in the expanded list row),
  // which a one-shot useState initializer wouldn't notice.
  /* eslint-disable react-hooks/set-state-in-effect -- URL→state sync requires sync setState */
  useEffect(() => {
    if (!copyFromId) return;

    setShowNewEntry(true);
    setCopyPrefill(null);
    setIsLoadingCopy(true);

    apiFetch(`/bookkeeping/journal-entries/${copyFromId}`)
      .then((res) => res.json())
      .then(({ data, error }: { data?: JournalEntry; error?: string }) => {
        if (error || !data) {
          toast({
            title: t("copy_failed_title"),
            description: error || t("copy_source_missing"),
            variant: "destructive",
          });
          return;
        }
        const sourceLines = ((data.lines || []) as JournalEntryLine[])
          .slice()
          .sort((a, b) => a.sort_order - b.sort_order);
        const lines: FormLine[] = sourceLines.map((l) => {
          const debit = Number(l.debit_amount) || 0;
          const credit = Number(l.credit_amount) || 0;
          return {
            account_number: l.account_number,
            debit_amount: debit > 0 ? debit.toFixed(2) : "",
            credit_amount: credit > 0 ? credit.toFixed(2) : "",
            line_description: l.line_description || "",
          };
        });
        setCopyPrefill({
          sourceId: copyFromId,
          sourceVoucherLabel: formatVoucher(data),
          lines,
          description: data.description || "",
          notes: data.notes || "",
        });
      })
      .catch(() => {
        toast({
          title: t("copy_failed_title"),
          description: t("copy_fetch_failed"),
          variant: "destructive",
        });
      })
      .finally(() => {
        setIsLoadingCopy(false);
        // Clear copy_from so a refresh doesn't re-trigger and so clicking the
        // same entry's Kopiera button again re-fires this effect.
        router.replace("/bookkeeping");
      });
  }, [copyFromId, toast, router]);

  // React to the skattekonto deep link the same way: consume the staged
  // payload (single-use, sessionStorage; the URL carries only the opaque id),
  // open the dialog prefilled, and clean the URL so a refresh doesn't
  // re-trigger. copy_from wins if both are somehow present. A missing or
  // invalid payload (shared/stale link) degrades to the plain list.
  useEffect(() => {
    if (copyFromId) return;
    const rawId = searchParams.get("skv_tx");
    if (!rawId) return;
    const prefill = takeSkvManualPrefill(rawId);
    router.replace("/bookkeeping");
    if (!prefill) return;
    setSkvLink(prefill);
    setCopyPrefill(null);
    setShowNewEntry(true);
  }, [searchParams, copyFromId, router]);
  /* eslint-enable react-hooks/set-state-in-effect */

  const skvPrefill = useMemo<SkvLinkPrefill | null>(() => {
    if (!skvLink) return null;
    return {
      transactionId: skvLink.transactionId,
      bannerLabel: [
        formatDate(skvLink.date),
        skvLink.text,
        formatCurrency(skvLink.amount),
      ]
        .filter(Boolean)
        .join(" • "),
      lines: buildSkvPrefillLines(skvLink) as FormLine[],
      description: skvLink.text,
      date: skvLink.date,
    };
  }, [skvLink]);

  // Link the created verifikat back to the skattekonto row. The entry exists
  // either way, so a failed link degrades to a loud toast pointing at the
  // manual "Matcha mot verifikat" path instead of silently orphaning the row.
  async function handleSkvEntryCreated(entryId: string) {
    if (!skvLink) return;
    const target = skvLink;
    setSkvLink(null);
    let reason = "";
    try {
      const res = await apiFetch(
        `/extensions/ext/skatteverket/skattekonto/transaktioner/${target.transactionId}/match`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ journal_entry_id: entryId }),
        },
      );
      if (res.ok) {
        toast({
          title: t("skv_link_success_title"),
          description: t("skv_link_success_description", {
            text: target.text,
          }),
        });
        return;
      }
      const json: unknown = await res.json().catch(() => null);
      reason = getErrorMessage(json ?? {}, { statusCode: res.status });
    } catch (err) {
      reason = err instanceof Error ? getErrorMessage(err) : "";
    }
    toast({
      title: t("skv_link_failed_title"),
      description: [reason, t("skv_link_failed_hint")]
        .filter(Boolean)
        .join(" "),
      variant: "destructive",
    });
  }

  // Fetch the next voucher number for today's fiscal period + default series.
  // Re-runs after each commit (refreshKey++) so the tab label stays current.
  useEffect(() => {
    let cancelled = false;
    apiFetch("/bookkeeping/voucher-sequences/next")
      .then((r) => r.json())
      .then(({ data }) => {
        if (cancelled) return;
        if (data?.next != null) {
          setNextVoucher({ next: data.next, series: data.series });
        } else {
          setNextVoucher(null);
        }
      })
      .catch(() => {
        if (!cancelled) setNextVoucher(null);
      });
    return () => {
      cancelled = true;
    };
  }, [refreshKey]);

  return (
    <div className="space-y-8">
      <PageHeader
        title={t("title")}
        action={
          <SplitButton
            // Remount once ui_state loads so the primary face re-resolves
            // to the persisted last-used mode.
            key={uiStateLoaded ? "loaded" : "initial"}
            persistKey="bookkeeping"
            initialModeKey={resolveInitialMode(
              uiState,
              "bookkeeping",
              createModes,
              "tomt",
            )}
            options={[
              {
                key: "tomt",
                label: nextVoucher
                  ? `${t("create_tomt")} (${nextVoucher.series}${nextVoucher.next})`
                  : t("create_tomt"),
                icon: Plus,
                description: t("create_tomt_desc"),
                onSelect: () => {
                  setCopyPrefill(null);
                  setSkvLink(null);
                  setShowNewEntry(true);
                },
              },
              {
                key: "mall",
                label: t("create_mall"),
                icon: LayoutTemplate,
                description: t("create_mall_desc"),
                onSelect: () => setShowTemplateDialog(true),
              },
              {
                key: "assistent",
                label: t("create_with_assistant"),
                icon: Sparkles,
                description: t("create_assistent_desc"),
                onSelect: () =>
                  openAgentSheet({
                    intentId: "verifikation.draft",
                    contextRef: "verifikation:new",
                  }),
              },
            ].filter((option) =>
              (createModes as readonly string[]).includes(option.key),
            )}
          />
        }
      />

      {/* refreshToken, NOT key: a created verifikat refreshes the list in
          place (dim + refetch) instead of remounting it into a spinner and
          losing expansion/selection/scroll. */}
      <JournalEntryList
        refreshToken={refreshKey}
        initialShowMissingOnly={initialShowMissingOnly}
        initialGapPeriodId={initialGapPeriodId}
        pristineSlot={
          <div className="animate-fade-in space-y-4">
            <StartCard
              card="ledger"
              layout="bleed-left"
              title={tStart("bookkeeping_title")}
              body={tStart("bookkeeping_body")}
              primary={{
                label: tStart("bookkeeping_primary"),
                href: "/import?mode=migration",
              }}
              secondary={{
                label: tStart("bookkeeping_secondary"),
                href: "/import?mode=sie",
              }}
            />
            {/* The split button's create modes, laid out as cards so the pristine
                page shows what the ledger can do instead of a bare table. */}
            <div
              className={cn(
                "grid gap-4",
                createModes.length === 3 ? "sm:grid-cols-3" : "sm:grid-cols-2",
              )}
            >
              {(
                [
                  ["mall", () => setShowTemplateDialog(true)],
                  [
                    "assistent",
                    () =>
                      openAgentSheet({
                        intentId: "verifikation.draft",
                        contextRef: "verifikation:new",
                      }),
                  ],
                  [
                    "tomt",
                    () => {
                      setCopyPrefill(null);
                      setSkvLink(null);
                      setShowNewEntry(true);
                    },
                  ],
                ] as const
              )
                .filter(([mode]) => createModes.includes(mode))
                .map(([mode, onClick]) => (
                  <button
                    key={mode}
                    type="button"
                    onClick={onClick}
                    className="rounded-lg border border-border bg-background p-4 text-left transition-colors duration-150 hover:bg-secondary/35 active:bg-secondary/35 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <div className="text-[13px] font-medium">
                      {tStart(`bookkeeping_mini_${mode}_title`)}
                    </div>
                    <p className="mt-1 text-xs leading-relaxed text-muted-foreground">
                      {tStart(`bookkeeping_mini_${mode}_body`)}
                    </p>
                  </button>
                ))}
            </div>
          </div>
        }
      />

      {showTemplateDialog && (
        <Suspense fallback={<DialogLoadingSkeleton />}>
          <TemplateBookDialog
            open
            onOpenChange={setShowTemplateDialog}
            onCreated={() => setRefreshKey((k) => k + 1)}
          />
        </Suspense>
      )}

      {showNewEntry && (
        <Suspense fallback={<DialogLoadingSkeleton />}>
          <NewJournalEntryDialog
            open
            onOpenChange={(o) => {
              setShowNewEntry(o);
              if (!o) {
                setCopyPrefill(null);
                setSkvLink(null);
              }
            }}
            onCreated={() => {
              setRefreshKey((k) => k + 1);
              setShowNewEntry(false);
              setCopyPrefill(null);
              // handleSkvEntryCreated runs from the same render's closure, so
              // clearing here doesn't rob it of the link target.
              setSkvLink(null);
            }}
            onEntryCreated={skvLink ? handleSkvEntryCreated : undefined}
            copyPrefill={copyPrefill}
            skvPrefill={skvPrefill}
            isLoading={isLoadingCopy}
          />
        </Suspense>
      )}
    </div>
  );
}

/** Accounted's src/app/(dashboard)/bookkeeping/loading.tsx. */
function BookkeepingLoading() {
  return (
    <div className="space-y-8">
      {/* Title (24px) + single "Nytt verifikat" split button (pill) */}
      <PageHeader
        title={<Skeleton className="h-4 w-40" />}
        action={<Skeleton className="h-9 w-36 rounded-full" />}
      />

      {/* Borderless table (JournalEntryList): header row + single-line rows */}
      <div>
        <div className="flex h-10 items-center gap-4 border-b border-border px-4">
          <Skeleton className="h-3 w-16" />
          <Skeleton className="ml-auto h-3 w-14" />
        </div>
        {[1, 2, 3, 4, 5, 6].map((i) => (
          <div
            key={i}
            className="flex items-center justify-between gap-4 border-b border-border px-4 py-3 last:border-b-0"
          >
            <Skeleton className="h-4 w-48" />
            <div className="flex items-center gap-6">
              <Skeleton className="h-4 w-16" />
              <Skeleton className="h-4 w-24" />
            </div>
          </div>
        ))}
      </div>
    </div>
  );
}
