"use client";

// Port of Accounted's src/app/(dashboard)/customers/page.tsx; its loading.tsx is the route's pendingComponent (ListPageSkeleton). Fortknox: fetch('/api/...') goes through apiFetch (the API path minus /api), next/navigation's router is useAppRouter, next/link is the router's Link, next/dynamic's lazy form is React.lazy behind a Suspense with the same skeleton, next-intl is use-intl. The import/export menu is import_export's stub (renders nothing).

import { Button } from "@fortknox/ui/components/button";
import { CreateDrawer } from "@fortknox/ui/components/create-drawer";
import {
  SHOW_MORE_STEP,
  ShowMoreFooter,
  SortableTh,
  TD_CLASS,
} from "@fortknox/ui/components/dry-table";
import { PageHeaderActions } from "@fortknox/ui/components/page-header-actions";
import { LateReveal, Skeleton } from "@fortknox/ui/components/skeleton";
import {
  TOOLBAR_SEARCH_END_CLASS,
  ToolbarSearch,
} from "@fortknox/ui/components/toolbar-search";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { createFileRoute, Link } from "@tanstack/react-router";
import { lazy, Suspense, useCallback, useMemo, useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { ListPageSkeleton } from "@/components/common/ListPageSkeleton";
import { LockClosedIcon, PlusIcon, UsersIcon } from "@/components/icons";
import { RegisterActionsMenu } from "@/components/import/RegisterActionsMenu";
import { AttnLine } from "@/components/ui/attn-line";
import {
  EmptyCustomers,
  EmptyState,
  LoadError,
} from "@/components/ui/empty-state";
import { customerListIdentifier } from "@/lib/customers/mask-personal-number";
import { compareCustomerNumbers } from "@/lib/customers/sort";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useCanWrite } from "@/lib/hooks/use-can-write";
import { useUrlSort } from "@/lib/hooks/use-url-sort";
import { invoiceTermsFor } from "@/lib/invoices/due-date";
import { useAppRouter } from "@/lib/navigation/app-router";
import {
  dominantPartyType,
  partyTypeSuffix,
} from "@/lib/parties/list-type-suffix";
import { useCompanySettings, useCustomers } from "@/lib/reference-data/hooks";
import { invalidateReferenceData } from "@/lib/reference-data/invalidate";
import { cn } from "@/lib/utils";
import type { CreateCustomerInput, Customer, CustomerType } from "@/types";

const CustomerForm = lazy(() => import("@/components/customers/CustomerForm"));

/** next/dynamic's loading state for CustomerForm, the Suspense fallback around it. */
function CustomerFormLoading() {
  return (
    <div className="space-y-4 py-4" role="status">
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-24 w-full" />
    </div>
  );
}

export const Route = createFileRoute("/_app/customers/")({
  component: CustomersPage,
  pendingComponent: ListPageSkeleton,
});

const CUSTOMER_TYPE_LABEL_KEYS: Record<CustomerType, string> = {
  individual: "type_individual",
  swedish_business: "type_swedish_business",
  eu_business: "type_eu_business",
  non_eu_business: "type_non_eu_business",
};

/** Tie order for the list's normal type: business first. */
const CUSTOMER_TYPE_ORDER: readonly CustomerType[] = [
  "swedish_business",
  "individual",
  "eu_business",
  "non_eu_business",
];

type SortColumn =
  | "customer_number"
  | "name"
  | "identifier"
  | "email"
  | "city"
  | "created_at";

const SORTABLE_COLUMNS: ReadonlyArray<SortColumn> = [
  "customer_number",
  "name",
  "identifier",
  "email",
  "city",
  "created_at",
];

// Business rows show org_number; individual rows show the masked
// personnummer the API returns, and a legacy individual row that still
// carries its personnummer in org_number shows that masked too, never raw.
function getIdentifier(customer: Customer): string {
  return customerListIdentifier(customer);
}

function compareStrings(a: string, b: string): number {
  return a.localeCompare(b, "sv", { sensitivity: "base" });
}

function CustomersPageInner() {
  const { canWrite } = useCanWrite();
  // The roster from the session cache (lib/reference-data): /api/customers
  // masks the personnummer column server-side (see the note that used to sit
  // on fetchCustomers), the list is shared with every customer picker, and
  // a revisit renders from cache. Skeleton only on the very first load.
  const {
    customers,
    isLoading: customersLoading,
    error: customersError,
    refresh: refreshCustomers,
  } = useCustomers();
  const isLoading = customersLoading && customers.length === 0;
  // A failed first load says so in place of the rows; a failed refresh keeps
  // the rows on screen and says so in one line above them.
  const loadFailed = Boolean(customersError) && customers.length === 0;
  const refreshFailed = Boolean(customersError) && customers.length > 0;
  const [searchTerm, setSearchTerm] = useState("");
  const [visibleCount, setVisibleCount] = useState(SHOW_MORE_STEP);
  const [isDialogOpen, setIsDialogOpen] = useState(false);
  const [isCreating, setIsCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  // Company default payment terms (Inställningar → Fakturering). Prefilled
  // into the new-customer form so it opens on the company's own default
  // instead of a hardcoded 30.
  // Default payment terms from the session-cached settings row; the dialog
  // falls back to 30 until (or unless) the company set one.
  const { settings: companySettings } = useCompanySettings();
  const companyDefaultTerms = companySettings
    ? invoiceTermsFor(undefined, companySettings.invoice_default_days)
    : null;
  const { toast } = useToast();
  const t = useTranslations("customers");
  const tCommon = useTranslations("common");
  const tEmpty = useTranslations("empty");
  const errorLocale = useLocale() as ErrorLocale;

  const router = useAppRouter();

  const resetVisible = useCallback(() => setVisibleCount(SHOW_MORE_STEP), []);
  const {
    column: sortColumn,
    direction: sortDir,
    toggle: updateSort,
  } = useUrlSort(SORTABLE_COLUMNS, "name", resetVisible);

  // A network error or a non-JSON 502 used to throw out of the handler and
  // leave the drawer spinning: every failure now ends in a sentence in the
  // drawer's footer, and the spinner always stops.
  async function handleCreateCustomer(data: CreateCustomerInput) {
    setIsCreating(true);
    setCreateError(null);
    try {
      const response = await apiFetch("/customers", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      });

      const result = await response.json().catch(() => null);

      if (!response.ok) {
        setCreateError(
          getErrorMessage(result, {
            context: "customer",
            statusCode: response.status,
            locale: errorLocale,
          }),
        );
        return;
      }
      toast({
        title: t("created_title"),
        description: t("created_description", { name: data.name }),
      });
      // Every picker shares the cached list: refresh it instead of patching
      // this page's copy.
      await invalidateReferenceData("ref:customers");
      setIsDialogOpen(false);
    } catch (err) {
      setCreateError(
        getErrorMessage(err, { context: "customer", locale: errorLocale }),
      );
    } finally {
      setIsCreating(false);
    }
  }

  const filteredCustomers = useMemo(() => {
    const term = searchTerm.trim().toLowerCase();
    if (!term) return customers;
    return customers.filter((c) => {
      return (
        c.name.toLowerCase().includes(term) ||
        // The customer's own number, so typing "1001" finds the customer the
        // company knows by that number and not just by name.
        c.customer_number?.toLowerCase().includes(term) ||
        c.email?.toLowerCase().includes(term) ||
        c.org_number?.includes(term) ||
        // The masked form, so this matches the last four digits. Against the
        // raw ciphertext it matched nothing, which read as "search is broken"
        // for anyone looking up a private customer by personnummer.
        c.personal_number?.includes(term) ||
        c.city?.toLowerCase().includes(term) ||
        c.notes?.toLowerCase().includes(term)
      );
    });
  }, [customers, searchTerm]);

  // The Kundnr column only earns its place in the column budget for companies
  // that actually number their customers: the field is optional (CustomerForm
  // says "leave empty if you do not use customer numbers"), and a permanently
  // blank column would squeeze the name column for everyone else.
  const hasCustomerNumbers = useMemo(
    () => customers.some((c) => Boolean(c.customer_number?.trim())),
    [customers],
  );

  const sortedCustomers = useMemo(() => {
    const arr = [...filteredCustomers];
    arr.sort((a, b) => {
      // Customer numbers are numeric strings, so they collate numerically
      // ('2' before '10'), not as text. See lib/customers/sort.ts.
      if (sortColumn === "customer_number") {
        const cmp = compareCustomerNumbers(
          a.customer_number,
          b.customer_number,
        );
        return sortDir === "asc" ? cmp : -cmp;
      }
      let av = "";
      let bv = "";
      switch (sortColumn) {
        case "name":
          av = a.name || "";
          bv = b.name || "";
          break;
        case "identifier":
          av = getIdentifier(a);
          bv = getIdentifier(b);
          break;
        case "email":
          av = a.email || "";
          bv = b.email || "";
          break;
        case "city":
          av = a.city || "";
          bv = b.city || "";
          break;
        case "created_at":
          av = a.created_at || "";
          bv = b.created_at || "";
          break;
      }
      const cmp = compareStrings(av, bv);
      return sortDir === "asc" ? cmp : -cmp;
    });
    return arr;
  }, [filteredCustomers, sortColumn, sortDir]);
  const visibleCustomers = sortedCustomers.slice(0, visibleCount);
  // The Typ column said "Svenskt företag eller organisation" on nearly every
  // row: the whole register's most common type goes unsaid, and a row of
  // another type carries it after the name.
  const dominantType = useMemo(
    () =>
      dominantPartyType(
        customers.map((c) => c.customer_type),
        CUSTOMER_TYPE_ORDER,
      ),
    [customers],
  );

  return (
    <div className="space-y-8">
      {/* Page header (concept scene 25): title + import/export menu + Ny kund */}
      <div className="page-header flex flex-col gap-4 sm:flex-row sm:items-center sm:justify-between">
        <h1 className="page-header-title">{t("title")}</h1>
        <PageHeaderActions className="flex flex-wrap items-center justify-end gap-2">
          <RegisterActionsMenu entity="customers" />
          <Button
            size="toolbar"
            disabled={!canWrite}
            title={!canWrite ? t("viewer_disabled_tooltip") : undefined}
            onClick={() => setIsDialogOpen(true)}
          >
            {canWrite ? (
              <PlusIcon className="h-4 w-4" />
            ) : (
              <LockClosedIcon className="h-4 w-4" />
            )}
            {t("new_customer")}
          </Button>
          {/* A small record is created in a drawer over its list (V7 creation
              forms): the list stays in place behind it. */}
          <CreateDrawer
            open={isDialogOpen}
            onOpenChange={(open) => {
              setIsDialogOpen(open);
              if (!open) setCreateError(null);
            }}
            title={t("new_customer")}
            formId="create-customer-form"
            submitLabel={t("create_submit")}
            submitting={isCreating}
            error={createError}
          >
            <Suspense fallback={<CustomerFormLoading />}>
              <CustomerForm
                onSubmit={handleCreateCustomer}
                isLoading={isCreating}
                initialData={
                  companyDefaultTerms !== null
                    ? { default_payment_terms: companyDefaultTerms }
                    : undefined
                }
                formId="create-customer-form"
              />
            </Suspense>
          </CreateDrawer>
        </PageHeaderActions>
      </div>

      {/* Toolbar: search at the right end (V7 list toolbars) */}
      <div className="flex flex-wrap items-center gap-2">
        <ToolbarSearch
          containerClassName={TOOLBAR_SEARCH_END_CLASS}
          placeholder={t("search_placeholder")}
          value={searchTerm}
          onChange={(e) => {
            setSearchTerm(e.target.value);
            setVisibleCount(SHOW_MORE_STEP);
          }}
        />
      </div>

      {refreshFailed && (
        <AttnLine
          action={{
            label: tCommon("retry"),
            onClick: () => void refreshCustomers(),
          }}
        >
          {tCommon("refresh_failed")}
        </AttnLine>
      )}

      {isLoading ? (
        <LateReveal>
          {[1, 2, 3, 4, 5, 6].map((i) => (
            <div
              key={i}
              className="flex h-11 items-center gap-8 border-b-hairline"
            >
              <Skeleton className="h-3.5 w-48" />
              <Skeleton className="ml-auto hidden h-3.5 w-28 lg:block" />
              <Skeleton className="hidden h-3.5 w-40 md:block" />
              <Skeleton className="hidden h-3.5 w-20 sm:block" />
            </div>
          ))}
        </LateReveal>
      ) : loadFailed ? (
        <LoadError
          title={t("load_failed_title")}
          onRetry={() => void refreshCustomers()}
        />
      ) : sortedCustomers.length === 0 ? (
        searchTerm ? (
          <div className="flex flex-wrap items-center gap-x-3 py-3 text-[13px] text-muted-foreground">
            <span data-ph-mask="">
              {t("no_search_results_description", { term: searchTerm })}
            </span>
            <Button variant="link" onClick={() => setSearchTerm("")}>
              {tCommon("clear_search")}
            </Button>
          </div>
        ) : canWrite ? (
          <EmptyCustomers onAction={() => setIsDialogOpen(true)} />
        ) : (
          // A read-only member gets the same empty state without the create action.
          <EmptyState
            icon={UsersIcon}
            title={tEmpty("preset_customers_title")}
            description={tEmpty("preset_customers_description")}
          />
        )
      ) : (
        <>
          <div className="-mx-2 overflow-x-auto">
            <table className="w-full border-collapse text-[13px]">
              <thead>
                <tr>
                  {hasCustomerNumbers && (
                    <SortableTh
                      direction={
                        sortColumn === "customer_number" ? sortDir : null
                      }
                      onSort={() => updateSort("customer_number")}
                      label={t("col_customer_number")}
                      className="hidden sm:table-cell"
                    />
                  )}
                  <SortableTh
                    direction={sortColumn === "name" ? sortDir : null}
                    onSort={() => updateSort("name")}
                    label={t("col_name")}
                    className="w-full"
                  />
                  <SortableTh
                    direction={sortColumn === "identifier" ? sortDir : null}
                    onSort={() => updateSort("identifier")}
                    label={t("col_identifier")}
                    className="hidden lg:table-cell"
                  />
                  <SortableTh
                    direction={sortColumn === "email" ? sortDir : null}
                    onSort={() => updateSort("email")}
                    label={t("col_email")}
                    className="hidden md:table-cell"
                  />
                  <SortableTh
                    direction={sortColumn === "city" ? sortDir : null}
                    onSort={() => updateSort("city")}
                    label={t("col_city")}
                    className="hidden sm:table-cell"
                  />
                </tr>
              </thead>
              <tbody className="stagger-enter">
                {visibleCustomers.map((customer) => {
                  const identifier = getIdentifier(customer);
                  const typeSuffix = partyTypeSuffix(
                    customer.customer_type,
                    dominantType,
                  );
                  return (
                    <tr
                      key={customer.id}
                      className="group cursor-pointer transition-colors duration-150 hover:bg-secondary/35"
                      onClick={() => router.push(`/customers/${customer.id}`)}
                    >
                      {hasCustomerNumbers && (
                        <td
                          className={cn(
                            TD_CLASS,
                            "hidden whitespace-nowrap tabular-nums text-muted-foreground sm:table-cell",
                          )}
                        >
                          {customer.customer_number || ""}
                        </td>
                      )}
                      {/* The VIES "Verifierad" mark lives on the customer
                          page: a success chip on most rows marks the normal
                          state, not an exception (convention 5). */}
                      <td className={cn(TD_CLASS, "max-w-0 w-full")}>
                        <span className="flex min-w-0 items-baseline gap-2">
                          <Link
                            to={`/customers/${customer.id}` as string}
                            className="min-w-0 truncate hover:underline"
                            title={customer.name}
                            onClick={(e) => e.stopPropagation()}
                          >
                            {customer.name}
                          </Link>
                          {typeSuffix &&
                            CUSTOMER_TYPE_LABEL_KEYS[typeSuffix] && (
                              <span className="shrink-0 text-xs text-muted-foreground">
                                {t(CUSTOMER_TYPE_LABEL_KEYS[typeSuffix])}
                              </span>
                            )}
                        </span>
                      </td>
                      <td
                        className={cn(
                          TD_CLASS,
                          "hidden whitespace-nowrap tabular-nums text-muted-foreground lg:table-cell",
                        )}
                      >
                        {identifier || ""}
                      </td>
                      <td
                        className={cn(
                          TD_CLASS,
                          "hidden max-w-[220px] truncate text-muted-foreground md:table-cell",
                        )}
                        title={customer.email || undefined}
                      >
                        {customer.email || ""}
                      </td>
                      <td
                        className={cn(
                          TD_CLASS,
                          "hidden whitespace-nowrap text-muted-foreground sm:table-cell",
                        )}
                      >
                        {customer.city || ""}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Footer note (concept pgnote) */}
          <p className="px-1 text-xs text-muted-foreground tabular-nums">
            {t("count_summary", { count: customers.length })}
          </p>

          <ShowMoreFooter
            shown={visibleCount}
            total={sortedCustomers.length}
            onMore={() => setVisibleCount((count) => count + SHOW_MORE_STEP)}
          />
        </>
      )}
    </div>
  );
}

function CustomersPage() {
  return (
    <Suspense fallback={<ListPageSkeleton />}>
      <CustomersPageInner />
    </Suspense>
  );
}
