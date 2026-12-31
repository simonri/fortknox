"use client";

// Port of Accounted's src/components/arkiv/ArkivHome.tsx.

import { Button } from "@fortknox/ui/components/button";
import { QUIET_LINK_CLASS } from "@fortknox/ui/components/dry-table";
import { PageHeader } from "@fortknox/ui/components/page-header";
import { useEffect, useMemo, useState } from "react";
import { useTranslations } from "use-intl";
import { Link } from "@/components/auth/HrefLink";
import { ArrowUpTrayIcon, LockClosedIcon } from "@/components/icons";
import { HelpPopover } from "@/components/ui/help-popover";
import { OpenOnParam } from "@/components/ui/open-on-param";
import { createRefreshCoalescer } from "@/lib/arkiv/refresh-coalescer";
import { useCanWrite } from "@/lib/hooks/use-can-write";
import { useSearchParams } from "@/lib/navigation/use-search-params";
import { ArkivSearch, SEARCH_MIN } from "./ArkivSearch";
import { ArkivTree, ArkivYearPicker } from "./ArkivTree";
import { UploadDrop } from "./UploadDrop";

/**
 * /arkiv: the header with upload, the search field, then every document as
 * folders (ArkivTree). While a search is on, the hits stand where the tree
 * was; `?q=` opens the page searching, so a link can land here with a
 * question ready. The search field sits right under the top
 * bar, so the header carries no "Sök" button of its own, and the way to ask
 * through the person's own assistant lives behind the "?" (convention 7).
 */
export function ArkivHome() {
  const t = useTranslations("arkiv");
  const params = useSearchParams();
  // A viewer uploads nothing: the button is locked and ?upload opens nothing.
  const { canWrite } = useCanWrite();
  const [uploading, setUploading] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  // Each landed upload asks the tree to reload; a batch of files gives one reload, not one per file (J17).
  const refresh = useMemo(
    () =>
      createRefreshCoalescer(() => setRefreshKey((k) => k + 1), {
        wait: 1500,
        maxWait: 8000,
      }),
    [],
  );
  useEffect(() => () => refresh.cancel(), [refresh]);
  const [query, setQuery] = useState(params.get("q") ?? "");
  const searching = query.trim().length >= SEARCH_MIN;
  const [year, setYear] = useState("all");

  return (
    <div className="space-y-6">
      {/* ?upload opens the drop zone: the Dokument area's create button links here. */}
      {canWrite && (
        <OpenOnParam param="upload" onOpen={() => setUploading(true)} />
      )}
      <PageHeader
        title={t("home_title")}
        help={
          <HelpPopover>
            <p>{t("home_help")}</p>
            <p className="mt-2">
              {t("search_ask_lead")}{" "}
              <Link
                href="/settings/api"
                className={`${QUIET_LINK_CLASS} text-foreground`}
              >
                {t("search_ask_link")}
              </Link>
              {t("search_ask_tail")}
            </p>
          </HelpPopover>
        }
        action={
          <Button
            size="toolbar"
            disabled={!canWrite}
            title={!canWrite ? t("viewer_disabled_tooltip") : undefined}
            onClick={() => setUploading((v) => !v)}
            aria-expanded={uploading}
          >
            {canWrite ? (
              <ArrowUpTrayIcon className="h-4 w-4" />
            ) : (
              <LockClosedIcon className="h-4 w-4" />
            )}
            {t("action_upload")}
          </Button>
        }
      />
      <ArkivSearch
        query={query}
        onQueryChange={setQuery}
        // The year narrows the folders, not a search: it steps aside while one is on.
        filters={
          searching ? undefined : (
            <ArkivYearPicker year={year} onYear={setYear} />
          )
        }
      />
      {uploading && canWrite && <UploadDrop onLanded={refresh.trigger} />}
      {!searching && (
        <ArkivTree
          refreshKey={refreshKey}
          year={year}
          onShowAllYears={() => setYear("all")}
        />
      )}
    </div>
  );
}
