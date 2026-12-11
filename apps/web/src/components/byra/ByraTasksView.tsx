"use client";

import { Badge } from "@fortknox/ui/components/badge";
import { Button } from "@fortknox/ui/components/button";
import {
  DestructiveConfirmDialog,
  useDestructiveConfirm,
} from "@fortknox/ui/components/destructive-confirm-dialog";
import { HOVER_REVEAL_CLASS } from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { SegmentedControl } from "@fortknox/ui/components/segmented-control";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate, useRouterState } from "@tanstack/react-router";
import {
  ChevronLeft,
  ChevronRight,
  ClipboardCheck,
  Pencil,
  Plus,
  Trash2,
  TrendingUp,
} from "lucide-react";
import { useMemo, useRef, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { ContextPicker } from "@/components/common/ContextPicker";
import { AttnLine } from "@/components/ui/attn-line";
import { EmptyState } from "@/components/ui/empty-state";
import { HelpPopover } from "@/components/ui/help-popover";
import { BYRA_TASKS_QUERY_ROOT } from "@/lib/byra/query";
import {
  dayHeading,
  weekdayName,
  weekNumber,
  weekRange,
} from "@/lib/byra/tasks/format";
import type {
  ByraTaskRuleView,
  ByraTasksPageData,
} from "@/lib/byra/tasks/load";
import {
  filterWeekByOwner,
  matchesOwner,
  type OwnerFilter,
  type TaskOccurrence,
  weekCounts,
  withTicks,
} from "@/lib/byra/tasks/week";
import { addDaysIso } from "@/lib/dates/iso";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { cn } from "@/lib/utils";
import { TaskRow } from "./TaskRow";
import { TaskRuleDialog } from "./TaskRuleDialog";

type View = "week" | "rules";

/** A tick made on this page: what it set, and whether it is still being saved. */
type PageTick = { done: TaskOccurrence["done"]; saving: boolean };

/**
 * components/ui/empty-state.tsx EmptyByraClients at the pin (canCreate and description; web_shell's copy is behind
 * the pin until its delta lands): the byrå has no clients yet, with the way to add one for an owner or admin.
 */
function EmptyByraClients({
  canCreate = false,
  description,
}: {
  canCreate?: boolean;
  description?: string;
}) {
  const tByra = useTranslations("byra");
  return (
    <EmptyState
      icon={TrendingUp}
      title={tByra("kpi_empty_title")}
      description={
        canCreate
          ? (description ?? tByra("kpi_empty_description"))
          : tByra("empty_clients_member")
      }
      {...(canCreate
        ? {
            actionLabel: tByra("empty_clients_action"),
            actionHref: "/clients",
          }
        : {})}
    />
  );
}

/**
 * Uppgifter in the byrå cockpit (#4152): the week's recurring tasks across the
 * clients by day, the ones left undone in earlier weeks as late, a filter per
 * owner, and the recurring tasks themselves. Ticking is shown at once and
 * kept on the server; a change to a rule reloads the page's data.
 *
 * Fortknox: the page's data is the byraTasksQuery of its week (GET /byra/tasks); router.refresh() re-reads it, and
 * `navigating` is the previous week still on screen while the next one loads (the transition of router.push). The
 * view and the owner are replaced in the URL through the router, which keeps them as the page's state (Accounted
 * wrote history.replaceState past Next's router), without a read.
 */
export default function ByraTasksView({
  data,
  navigating = false,
}: {
  data: ByraTasksPageData;
  navigating?: boolean;
}) {
  const t = useTranslations("byra_tasks");
  const locale = useLocale();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const pathname = useRouterState({ select: (s) => s.location.pathname });
  const searchStr = useRouterState({ select: (s) => s.location.searchStr });
  const searchParams = new URLSearchParams(searchStr);
  const { toast } = useToast();
  const { dialogProps, confirm } = useDestructiveConfirm();

  // The view and the owner filter are the URL's (also after Back and Forward); a person no longer in the team reads as everyone.
  const view: View = searchParams.get("view") === "rules" ? "rules" : "week";
  const asked = searchParams.get("person");
  const owner =
    asked && (asked === "none" || data.members.some((m) => m.userId === asked))
      ? asked
      : "all";
  // Open apart from the rule shown, so a closing edit dialog keeps its rule until it has faded out. Each open is
  // a session: a save that ends after its dialog was closed (and maybe opened again) never closes the new one.
  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogRule, setDialogRule] = useState<ByraTaskRuleView | undefined>(
    undefined,
  );
  const [dialogSession, setDialogSession] = useState(0);
  const currentSession = useRef(0);
  // Ticks made on this page, laid over the data until a read has them: one still saving stays over every read
  // (it may have started before the save), one saved gives way to the next read, which has the last word (a
  // colleague may have changed it since). Each saved tick asks for that read.
  const [pageTicks, setPageTicks] = useState<ReadonlyMap<string, PageTick>>(
    () => new Map(),
  );
  const [readOf, setReadOf] = useState(data);
  if (readOf !== data) {
    setReadOf(data);
    setPageTicks(
      (prev) => new Map([...prev].filter(([, tick]) => tick.saving)),
    );
  }
  const [busy, setBusy] = useState<ReadonlySet<string>>(new Set());

  const rulesById = useMemo(
    () => new Map(data.rules.map((r) => [r.id, r])),
    [data.rules],
  );
  // The clients whose tasks this person can tick and change; a viewer membership only reads.
  const writable = useMemo(
    () =>
      new Set(
        data.members.find((m) => m.userId === data.userId)?.companyIds ?? [],
      ),
    [data.members, data.userId],
  );
  const nameOf = (userId: string | null | undefined) =>
    userId ? (data.names[userId] ?? null) : null;
  const openDialog = (rule?: ByraTaskRuleView) => {
    currentSession.current += 1;
    setDialogSession(currentSession.current);
    setDialogRule(rule);
    setDialogOpen(true);
  };
  const filter: OwnerFilter =
    owner === "all"
      ? { kind: "all" }
      : owner === "none"
        ? { kind: "none" }
        : { kind: "person", userId: owner };
  const ticks = new Map([...pageTicks].map(([key, tick]) => [key, tick.done]));
  const week = filterWeekByOwner(
    withTicks(data.week, ticks, data.today),
    filter,
  );
  const counts = weekCounts(week);
  const rules = data.rules.filter((rule) => matchesOwner(rule.ownerId, filter));
  const daysWithTasks = week.days.filter((day) => day.tasks.length > 0);

  /** This page's URL with one search param set, or left out for null. */
  const hrefWith = (key: string, value: string | null) => {
    const params = new URLSearchParams(searchParams.toString());
    if (value === null) params.delete(key);
    else params.set(key, value);
    const query = params.toString();
    return query ? `${pathname}?${query}` : pathname;
  };

  /** The URL without a read: the view and the owner live in the page. */
  const replaceParam = (key: string, value: string | null) =>
    void navigate({
      href: hrefWith(key, value),
      replace: true,
      resetScroll: false,
    });

  const goToWeek = (weekStart: string | null) =>
    void navigate({ href: hrefWith("week", weekStart), resetScroll: false });

  /** router.refresh(): read the page's data again. */
  const refresh = () =>
    void queryClient.invalidateQueries({
      queryKey: BYRA_TASKS_QUERY_ROOT,
    });

  const scheduleOf = (rule: ByraTaskRuleView | undefined): string | null => {
    if (!rule) return null;
    return rule.cadence === "weekly" && rule.weekday
      ? t("schedule_weekly", { weekday: weekdayName(rule.weekday, locale) })
      : t("schedule_monthly", { day: rule.month_day ?? 0 });
  };

  const showError = (json: unknown) =>
    toast({
      title: getErrorMessage(json, {
        locale: locale as ErrorLocale,
        fallback: t("error_toast"),
      }),
      variant: "destructive",
    });

  /** Lays a tick over the data, or takes it away again (undefined). */
  const setPageTick = (key: string, tick: PageTick | undefined) =>
    setPageTicks((prev) => {
      const next = new Map(prev);
      if (tick) next.set(key, tick);
      else next.delete(key);
      return next;
    });

  async function toggle(task: TaskOccurrence, done: boolean) {
    const before = pageTicks.get(task.key);
    setPageTick(task.key, {
      done: done ? { byId: data.userId, at: new Date().toISOString() } : null,
      saving: true,
    });
    setBusy((prev) => new Set(prev).add(task.key));
    try {
      const response = await apiFetch(
        `/byra/tasks/rules/${task.ruleId}/done/${task.dueDate}`,
        { method: done ? "PUT" : "DELETE" },
      );
      const json = (await response.json().catch(() => null)) as {
        data?: { done: { done_by: string | null; done_at: string } | null };
      } | null;
      if (!response.ok) {
        setPageTick(task.key, before);
        showError(json);
        return;
      }
      const saved = json?.data?.done;
      setPageTick(task.key, {
        done: saved ? { byId: saved.done_by, at: saved.done_at } : null,
        saving: false,
      });
      refresh();
    } catch {
      setPageTick(task.key, before);
      showError(null);
    } finally {
      setBusy((prev) => {
        const next = new Set(prev);
        next.delete(task.key);
        return next;
      });
    }
  }

  function remove(rule: ByraTaskRuleView) {
    void confirm(
      {
        title: t("remove_title"),
        description: t("remove_description", {
          title: rule.title,
          client: rule.companyName,
        }),
        confirmLabel: t("remove_confirm"),
      },
      async () => {
        const response = await apiFetch(`/byra/tasks/rules/${rule.id}`, {
          method: "DELETE",
        });
        if (!response.ok) {
          showError(await response.json().catch(() => null));
          throw new Error("remove refused");
        }
        toast({ title: t("removed_toast") });
        refresh();
      },
    );
  }

  const ownerItems = [
    { id: "all", label: t("owner_all") },
    ...data.members.map((m) => ({
      id: m.userId,
      label:
        m.userId === data.userId ? t("owner_you", { name: m.name }) : m.name,
    })),
    { id: "none", label: t("owner_none") },
  ];
  const ownerLabel =
    ownerItems.find((item) => item.id === owner)?.label ?? t("owner_all");
  const canCreate = data.available && writable.size > 0;

  const header = (
    <PageHeader
      title={t("title")}
      help={<HelpPopover>{t("help")}</HelpPopover>}
      action={
        <Button size="sm" onClick={() => openDialog()} disabled={!canCreate}>
          <Plus className="h-4 w-4" aria-hidden="true" />
          {t("new_task")}
        </Button>
      }
    />
  );

  if (data.clients.length === 0) {
    return (
      <div className="space-y-8">
        {header}
        <EmptyByraClients
          canCreate={data.role === "owner" || data.role === "admin"}
          description={t("no_clients")}
        />
      </div>
    );
  }

  const rowProps = (task: TaskOccurrence) => {
    const rule = rulesById.get(task.ruleId);
    return {
      task,
      ownerName: nameOf(task.ownerId),
      doneByName: nameOf(task.done?.byId),
      schedule: scheduleOf(rule),
      canWrite: writable.has(task.companyId),
      busy: busy.has(task.key),
      onToggle: toggle,
      onEdit: rule ? () => openDialog(rule) : null,
      onRemove: rule ? () => remove(rule) : null,
    };
  };

  const noRulesAtAll =
    data.available &&
    data.rules.length === 0 &&
    data.week.late.length === 0 &&
    data.week.days.every((d) => d.tasks.length === 0);

  return (
    <div className="space-y-8">
      {header}

      {!data.available && <AttnLine>{t("unavailable")}</AttnLine>}

      {noRulesAtAll ? (
        <EmptyState
          icon={ClipboardCheck}
          title={t("empty_title")}
          description={t("empty_description")}
          actionLabel={canCreate ? t("new_task") : undefined}
          onAction={canCreate ? () => openDialog() : undefined}
        />
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl<View>
              value={view}
              onChange={(next) =>
                replaceParam("view", next === "rules" ? "rules" : null)
              }
              options={[
                { value: "week", label: t("view_week") },
                {
                  value: "rules",
                  label: t("view_rules"),
                  count: data.rules.length,
                },
              ]}
              aria-label={t("view_label")}
            />
            {view === "week" && (
              <div className="flex items-center gap-1">
                <Button
                  size="icon-sm"
                  variant="ghost"
                  aria-label={t("prev_week")}
                  onClick={() => goToWeek(addDaysIso(week.weekStart, -7))}
                >
                  <ChevronLeft className="h-4 w-4" aria-hidden="true" />
                </Button>
                <span className="whitespace-nowrap px-1 text-sm tabular-nums">
                  <span className="font-medium text-foreground">
                    {t("week_label", { week: weekNumber(week.weekLabel) })}
                  </span>
                  <span className="hidden text-muted-foreground sm:inline">
                    {" "}
                    · {weekRange(week.weekStart, week.weekEnd, locale)}
                  </span>
                </span>
                <Button
                  size="icon-sm"
                  variant="ghost"
                  aria-label={t("next_week")}
                  onClick={() => goToWeek(addDaysIso(week.weekStart, 7))}
                >
                  <ChevronRight className="h-4 w-4" aria-hidden="true" />
                </Button>
                {!week.isCurrentWeek && (
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => goToWeek(null)}
                  >
                    {t("this_week")}
                  </Button>
                )}
              </div>
            )}
            <div className="ml-auto">
              <ContextPicker
                items={ownerItems}
                value={owner}
                onChange={(id) =>
                  replaceParam("person", id === "all" ? null : id)
                }
                triggerLabel={ownerLabel}
                ariaLabel={t("owner_picker")}
              />
            </div>
          </div>

          {view === "week" ? (
            <div
              className={cn(
                "space-y-8 transition-opacity duration-150",
                navigating && "opacity-60",
              )}
            >
              <p className="text-sm text-muted-foreground">
                <span className="font-medium text-strong">
                  {t("summary_tasks", { count: counts.tasks })}
                </span>
                {" · "}
                {t("summary_done", { count: counts.done })}
                {" · "}
                <span className={cn(counts.late > 0 && "text-attn")}>
                  {t("summary_late", { count: counts.late })}
                </span>
              </p>

              {week.late.length > 0 && (
                <section className="space-y-2">
                  <h2 className="text-sm font-medium text-muted-foreground">
                    {t("late_title")}
                  </h2>
                  <ul className="stagger-enter">
                    {week.late.map((task) => (
                      <TaskRow key={task.key} {...rowProps(task)} showDate />
                    ))}
                  </ul>
                </section>
              )}

              {daysWithTasks.map((day) => (
                <section key={day.date} className="space-y-2">
                  <h2 className="text-sm font-medium text-muted-foreground">
                    {dayHeading(day.date, locale)}
                    {day.date === data.today && (
                      <span className="text-foreground"> · {t("today")}</span>
                    )}
                  </h2>
                  <ul className="stagger-enter">
                    {day.tasks.map((task) => (
                      <TaskRow key={task.key} {...rowProps(task)} />
                    ))}
                  </ul>
                </section>
              ))}

              {daysWithTasks.length === 0 && week.late.length === 0 && (
                <p className="text-sm text-muted-foreground">
                  {filter.kind === "all"
                    ? t("empty_week")
                    : t("empty_filtered")}
                </p>
              )}
            </div>
          ) : (
            <ul className="stagger-enter">
              {rules.map((rule) => (
                <li
                  key={rule.id}
                  className="group flex min-h-11 items-center gap-3 border-b-hairline px-2 transition-colors duration-150 hover:bg-secondary/35"
                >
                  <span className="min-w-0 flex-1 truncate text-sm">
                    <span className="font-medium text-foreground">
                      {rule.title}
                    </span>
                    <span className="text-muted-foreground" data-ph-mask="">
                      {" · "}
                      {rule.companyName}
                    </span>
                    <span className="text-muted-foreground sm:hidden">
                      {" "}
                      · {scheduleOf(rule)}
                    </span>
                  </span>
                  <span className="hidden w-44 shrink-0 truncate text-xs text-muted-foreground sm:inline">
                    {scheduleOf(rule)}
                  </span>
                  <span
                    className="hidden w-40 shrink-0 truncate text-xs text-muted-foreground md:inline"
                    data-ph-mask=""
                  >
                    {nameOf(rule.ownerId)}
                  </span>
                  {!rule.ownerId && (
                    <Badge variant="outline">{t("no_owner_chip")}</Badge>
                  )}
                  <span
                    className={cn(
                      "flex shrink-0 items-center gap-1",
                      HOVER_REVEAL_CLASS,
                      !writable.has(rule.company_id) && "invisible",
                    )}
                  >
                    <Button
                      size="icon"
                      variant="ghost"
                      aria-label={t("edit_named", {
                        title: rule.title,
                        client: rule.companyName,
                      })}
                      onClick={() => openDialog(rule)}
                    >
                      <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                    <Button
                      size="icon"
                      variant="ghost"
                      aria-label={t("remove_named", {
                        title: rule.title,
                        client: rule.companyName,
                      })}
                      onClick={() => remove(rule)}
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                  </span>
                </li>
              ))}
              {rules.length === 0 && (
                <li className="py-3 text-sm text-muted-foreground">
                  {t("empty_filtered")}
                </li>
              )}
            </ul>
          )}
        </>
      )}

      <TaskRuleDialog
        open={dialogOpen}
        onOpenChange={setDialogOpen}
        rule={dialogRule}
        session={dialogSession}
        clients={data.clients.filter((client) => writable.has(client.id))}
        members={data.members}
        currentUserId={data.userId}
        onSaved={(message, session) => {
          toast({ title: message });
          if (session === currentSession.current) setDialogOpen(false);
          refresh();
        }}
      />
      <DestructiveConfirmDialog {...dialogProps} />
    </div>
  );
}
