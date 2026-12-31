"use client";

// Port of Accounted's src/components/arkiv/ArkivAgreements.tsx.

import { Badge } from "@fortknox/ui/components/badge";
import { Button } from "@fortknox/ui/components/button";
import {
  QUIET_LINK_CLASS,
  TD_CLASS,
  TH_CLASS,
} from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@fortknox/ui/components/select";
import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import {
  TOOLBAR_FIELD_CLASS,
  TOOLBAR_SEARCH_END_CLASS,
  ToolbarSearch,
} from "@fortknox/ui/components/toolbar-search";
import { useEffect, useMemo, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { EmptyState, LoadError } from "@/components/ui/empty-state";
import { HelpPopover } from "@/components/ui/help-popover";
import { fileLinkProps } from "@/lib/arkiv/file-link";
import type { AgreementKind, AgreementListItem } from "@/lib/arkiv/views";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useAppRouter } from "@/lib/navigation/app-router";
import { cn, formatDateLong, formatRowAmount } from "@/lib/utils";
import { inlineHref } from "./DefList";

const KINDS: AgreementKind[] = ["rental", "lease", "loan", "subscription"];

/**
 * The agreements table: type dropdown and search on the left (decision 8 of
 * the plan), no attention line. Every row's source opens the document at the
 * page the amount was read from.
 */
export function ArkivAgreements() {
  const t = useTranslations("arkiv");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const router = useAppRouter();
  const [items, setItems] = useState<AgreementListItem[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [kind, setKind] = useState<"all" | AgreementKind>("all");
  const [query, setQuery] = useState("");
  // Bumped by "Försök igen" to run the fetch again.
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    apiFetch("/arkiv/agreements")
      .then(async (res) => {
        if (!res.ok) throw new Error(String(res.status));
        const { data } = (await res.json()) as { data: AgreementListItem[] };
        if (!cancelled) setItems(data);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [attempt]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (items ?? []).filter(
      (a) =>
        (kind === "all" || a.kind === kind) &&
        (!needle ||
          `${a.title} ${a.counterparty.name ?? ""}`
            .toLowerCase()
            .includes(needle)),
    );
  }, [items, kind, query]);

  const periodLabel = (period: AgreementListItem["period"]) =>
    period ? t(`period_${period}`) : "";

  return (
    <div className="space-y-6">
      <PageHeader
        title={t("agreements_title")}
        help={<HelpPopover>{t("agreements_help")}</HelpPopover>}
      />

      <div className="flex flex-wrap items-center gap-2">
        <Select
          value={kind}
          onValueChange={(v) => setKind(v as "all" | AgreementKind)}
        >
          <SelectTrigger
            className={cn(TOOLBAR_FIELD_CLASS, "w-auto gap-1.5")}
            aria-label={t("col_type")}
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">{t("all_agreements")}</SelectItem>
            {KINDS.map((k) => (
              <SelectItem key={k} value={k}>
                {t(`types.agreement.${k}` as never)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <ToolbarSearch
          id="agreement-search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder={t("search_agreements")}
          containerClassName={TOOLBAR_SEARCH_END_CLASS}
        />
      </div>

      {failed && (
        <LoadError
          onRetry={() => {
            setFailed(false);
            setAttempt((n) => n + 1);
          }}
        />
      )}
      {!items && !failed && (
        <LateReveal className="space-y-3">
          <Skeleton className="h-6 w-1/3" />
          <Skeleton className="h-6 w-2/3" />
        </LateReveal>
      )}
      {items && items.length === 0 && (
        <EmptyState
          title={t("agreements_empty_title")}
          description={t("agreements_empty_body")}
        />
      )}
      {items && items.length > 0 && visible.length === 0 && (
        // No hits for the search or the type: one line in the list.
        <div className="flex flex-wrap items-center gap-x-3 py-3 text-[13px] text-muted-foreground">
          {query.trim() ? (
            <>
              <span data-ph-mask="">
                {t("search_empty", { query: query.trim() })}
              </span>
              <Button variant="link" onClick={() => setQuery("")}>
                {tCommon("clear_search")}
              </Button>
            </>
          ) : (
            <span>{t("agreements_filter_empty")}</span>
          )}
        </div>
      )}
      {items && visible.length > 0 && (
        // Six nowrap heads need ~600px: on a phone the table scrolls in place instead of the page.
        <div className="-mx-2 overflow-x-auto">
          <table className="w-full border-collapse text-[13px]">
            <thead>
              <tr>
                <th className={`${TH_CLASS} pl-0`}>{t("col_agreement")}</th>
                <th className={`${TH_CLASS} text-right`}>{t("col_amount")}</th>
                <th className={TH_CLASS}>{t("col_next_payment")}</th>
                <th className={TH_CLASS}>{t("col_ends")}</th>
                <th className={TH_CLASS}>{t("col_notice")}</th>
                <th className={`${TH_CLASS} pr-0`}>{t("col_source")}</th>
              </tr>
            </thead>
            <tbody>
              {visible.map((a) => (
                <tr
                  key={a.id}
                  className="cursor-pointer hover:bg-secondary/35"
                  onClick={() => router.push(`/arkiv/avtal/${a.id}`)}
                >
                  <td className={`${TD_CLASS} pl-0`}>
                    <div className="flex min-w-0 items-center gap-2">
                      <span className="truncate" title={a.title}>
                        {a.title.length > 64
                          ? `${a.title.slice(0, 63)}…`
                          : a.title}
                      </span>
                      {a.duplicate ? (
                        <Badge variant="warning">
                          {t("agreement_duplicate_chip")}
                        </Badge>
                      ) : null}
                    </div>
                    <div className="text-xs text-muted-foreground">
                      {t(`types.agreement.${a.kind}` as never)}
                      {a.counterparty.name ? ` · ${a.counterparty.name}` : ""}
                      {a.status === "ended" ? ` · ${t("agreement_ended")}` : ""}
                    </div>
                  </td>
                  <td className={`${TD_CLASS} text-right tabular-nums`}>
                    {a.amount != null
                      ? formatRowAmount(a.amount, a.currency)
                      : ""}
                    {a.amount != null && a.period ? (
                      <span className="text-muted-foreground">
                        {" "}
                        {periodLabel(a.period)}
                      </span>
                    ) : null}
                  </td>
                  <td className={`${TD_CLASS} tabular-nums`}>
                    {a.next_payment ? (
                      <>
                        {formatDateLong(a.next_payment.due_on, locale)}
                        <span className="text-muted-foreground">
                          {" "}
                          ·{" "}
                          {formatRowAmount(
                            a.next_payment.amount,
                            a.next_payment.currency,
                          )}
                        </span>
                        <span
                          className={
                            a.next_payment.status === "missed"
                              ? " text-destructive"
                              : " text-muted-foreground"
                          }
                        >
                          {" "}
                          · {t(`obligation_${a.next_payment.status}`)}
                        </span>
                      </>
                    ) : (
                      ""
                    )}
                  </td>
                  <td className={`${TD_CLASS} tabular-nums`}>
                    {a.ends_on ? formatDateLong(a.ends_on, locale) : ""}
                  </td>
                  <td className={`${TD_CLASS} tabular-nums`}>
                    {a.notice_deadline
                      ? formatDateLong(a.notice_deadline.due_date, locale)
                      : ""}
                  </td>
                  <td className={`${TD_CLASS} pr-0`}>
                    <a
                      {...fileLinkProps(
                        inlineHref(a.source.document_id, a.source.page),
                      )}
                      className={QUIET_LINK_CLASS}
                      title={a.source.file_name}
                    >
                      {a.source.page
                        ? t("source_page", { page: a.source.page })
                        : t("source_open")}
                    </a>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
