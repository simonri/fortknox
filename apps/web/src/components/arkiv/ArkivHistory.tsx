"use client";

// Port of Accounted's src/components/arkiv/ArkivHistory.tsx.

import { QUIET_LINK_CLASS } from "@fortknox/ui/components/dry-table";
import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import { useEffect, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { Link } from "@/components/auth/HrefLink";
import { EmptyState, LoadError } from "@/components/ui/empty-state";
import type { HistoryEvent } from "@/lib/arkiv/views";
import { useAttribution } from "@/lib/attribution/use-attribution";
import { DOC_TYPES } from "@/lib/documents/classify/taxonomy";
import { apiFetch } from "@/lib/extensions/api-fetch";

/** /arkiv/historik: one line per thing that happened to a document, newest first. */
export function ArkivHistory() {
  const t = useTranslations("arkiv");
  const locale = useLocale();
  const [events, setEvents] = useState<HistoryEvent[] | null>(null);
  const [failed, setFailed] = useState(false);
  // Bumped by "Försök igen" to run the fetch again.
  const [attempt, setAttempt] = useState(0);
  const { format: attribute } = useAttribution();

  useEffect(() => {
    let cancelled = false;
    apiFetch("/arkiv/history")
      .then(async (res) => {
        if (!res.ok) throw new Error(String(res.status));
        const json = (await res.json()) as { data: { events: HistoryEvent[] } };
        if (!cancelled) setEvents(json.data.events);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  if (failed) {
    return (
      <LoadError
        onRetry={() => {
          setFailed(false);
          setAttempt((n) => n + 1);
        }}
      />
    );
  }
  if (!events) {
    return (
      <LateReveal>
        <Skeleton className="h-40 w-full" />
      </LateReveal>
    );
  }
  if (events.length === 0) return <EmptyState title={t("history_empty")} />;

  const when = (iso: string) =>
    new Date(iso).toLocaleString(locale === "sv" ? "sv-SE" : "en-GB", {
      dateStyle: "medium",
      timeStyle: "short",
    });
  // A key or a service account is named with the person it acted for (lib/attribution).
  const actorLabel = (e: HistoryEvent) =>
    e.actor.kind === "api_key" || e.actor.kind === "service_account"
      ? attribute({
          actorType: e.actor.kind,
          actorLabel: e.actor.label,
          userId: e.actor.user_id,
        })
      : (e.actor.label ?? t(`history_actor_${e.actor.kind}` as never));
  const detailLabel = (e: HistoryEvent) =>
    e.detail &&
    (e.kind === "typed" || e.kind === "retyped") &&
    (DOC_TYPES as readonly string[]).includes(e.detail)
      ? t(`types.${e.detail}` as never)
      : e.detail;

  return (
    <ul className="m-0 list-none divide-y divide-border p-0">
      {events.map((e) => (
        <li
          key={e.id}
          className="grid gap-x-4 gap-y-0.5 py-2 text-[13px] sm:grid-cols-[150px_minmax(0,1fr)]"
        >
          <span className="tabular-nums text-muted-foreground">
            {when(e.at)}
          </span>
          <span>
            <span className="text-muted-foreground">{actorLabel(e)}</span>
            {" · "}
            {t(`history_event_${e.kind}` as never)}
            {detailLabel(e) ? (
              <span className="text-muted-foreground">{` · ${detailLabel(e)}`}</span>
            ) : null}
            {e.document ? (
              <>
                {" · "}
                <Link
                  href={`/arkiv/dokument/${e.document.id}`}
                  className={QUIET_LINK_CLASS}
                >
                  {e.document.file_name || e.document.id}
                </Link>
              </>
            ) : null}
          </span>
        </li>
      ))}
    </ul>
  );
}
