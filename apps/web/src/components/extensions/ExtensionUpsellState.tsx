"use client";

import { EmptyState } from "@/components/ui/empty-state";
import { resolveIcon } from "@/lib/extensions/icon-resolver";

interface ExtensionUpsellStateProps {
  iconName?: string;
  title: string;
  description: string;
  ctaLabel: string;
  ctaHref: string;
}

/**
 * Paywall state for a gated extension workspace, rendered when the active
 * company lacks the required capability.
 *
 * Accounted made this a client component because its server page could not
 * pass a resolved icon component across the RSC boundary. The SPA has no such
 * boundary, but the props stay plain strings (the icon NAME, resolved here),
 * same as DashboardNav and the command palette do.
 */
export function ExtensionUpsellState({
  iconName,
  title,
  description,
  ctaLabel,
  ctaHref,
}: ExtensionUpsellStateProps) {
  const Icon = iconName ? resolveIcon(iconName) : undefined;
  // /e/* is a full-bleed route (MainContainer adds no padding there), so the
  // state brings the page's own gutter.
  return (
    <div className="px-4 pb-8 pt-4 md:px-6">
      <EmptyState
        icon={Icon}
        title={title}
        description={description}
        actionLabel={ctaLabel}
        actionHref={ctaHref}
      />
    </div>
  );
}
