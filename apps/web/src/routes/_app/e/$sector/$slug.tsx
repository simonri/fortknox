"use client";

import { useQuery, useSuspenseQuery } from "@tanstack/react-query";
import { createFileRoute, notFound } from "@tanstack/react-router";
import { useTranslations } from "use-intl";
import { ExtensionSandboxLockState } from "@/components/extensions/ExtensionSandboxLockState";
import ExtensionWorkspaceLoader from "@/components/extensions/ExtensionWorkspaceLoader";
import { ExtensionWorkspaceLoading } from "@/components/extensions/ExtensionWorkspaceLoading";
import { ReplaceRoute } from "@/components/system/ReplaceRoute";
import { EmptyState } from "@/components/ui/empty-state";
import { useCompany } from "@/contexts/CompanyContext";
import type { DashboardContext } from "@/lib/dashboard/context";
import { dashboardContextQuery } from "@/lib/dashboard/query";
import {
  extensionDescriptionKey,
  extensionNameKey,
} from "@/lib/extensions/i18n";
import { resolveIcon } from "@/lib/extensions/icon-resolver";
import type { ExtensionDefinition } from "@/lib/extensions/types";
import { pageRead } from "@/lib/navigation/page-read";
import { useSearchParams } from "@/lib/navigation/use-search-params";

/** GET /e/{sector}/{slug}'s data (api.workspace.extension_page). */
export type ExtensionPageAnswer =
  | { shown: "redirect"; href: string; definition: null }
  | { shown: "not_found"; href: null; definition: null }
  | {
      shown: "sandbox_lock" | "paywall" | "workspace";
      href: null;
      definition: ExtensionDefinition;
    };

/**
 * Port of Accounted's src/app/(dashboard)/e/[sector]/[slug]/page.tsx; its loading.tsx is the pendingComponent.
 * Fortknox: which of its five answers the address gets (the Inkorg redirect, not found, the sandbox lock, the
 * capability block, the workspace) is decided on the server, by GET /e/{sector}/{slug}, which is handed the page's
 * own query; this route draws the answer. A workspace whose capability the company does not hold is blocked without
 * Accounted's upgrade offer: Fortknox sells nothing (RULINGS 17).
 */
export const Route = createFileRoute("/_app/e/$sector/$slug")({
  component: ExtensionWorkspacePage,
  pendingComponent: ExtensionWorkspaceLoading,
});

function ExtensionWorkspacePage() {
  const { sector, slug } = Route.useParams();
  const query = useSearchParams().toString();
  const t = useTranslations("extensions");
  const { company } = useCompany();
  // The layout reads it before any page mounts.
  const context = useQuery(dashboardContextQuery()).data as
    | DashboardContext
    | undefined;
  const { data: page } = useSuspenseQuery(
    pageRead<ExtensionPageAnswer>(
      `/e/${encodeURIComponent(sector)}/${encodeURIComponent(slug)}${query ? `?${query}` : ""}`,
      company?.id ?? null,
    ),
  );

  if (page.shown === "redirect") return <ReplaceRoute to={page.href} />;
  if (page.shown === "not_found") throw notFound();

  const { definition } = page;
  // The manifest ships Swedish-only name/description; the slug maps to a
  // translated pair at the render layer (lib/extensions/i18n), same as the
  // sidebar. Fall back to the manifest for a slug with no mapping yet.
  const nameKey = extensionNameKey(slug);
  const descriptionKey = extensionDescriptionKey(slug);
  const name = nameKey ? t(nameKey as never) : definition.name;
  const description = descriptionKey
    ? t(descriptionKey as never)
    : definition.description;

  if (page.shown === "sandbox_lock") {
    return (
      <ExtensionSandboxLockState
        iconName={definition.icon}
        title={t("sandbox_locked_title", { name })}
        description={description}
        note={t("sandbox_locked_note")}
        ctaLabel={t("sandbox_locked_cta")}
      />
    );
  }

  if (page.shown === "paywall") {
    return (
      <div className="px-4 pb-8 pt-4 md:px-6">
        <EmptyState
          icon={resolveIcon(definition.icon)}
          title={name}
          description={description}
        />
      </div>
    );
  }

  return (
    <ExtensionWorkspaceLoader
      sector={sector}
      slug={slug}
      definition={definition}
      userId={context?.user.id ?? ""}
    />
  );
}
