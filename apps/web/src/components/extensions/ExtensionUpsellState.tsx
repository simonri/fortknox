"use client";

import { Button } from "@fortknox/ui/components/button";
import { Link } from "@tanstack/react-router";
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
  return (
    <EmptyState icon={Icon} title={title} description={description}>
      <Link to={ctaHref}>
        <Button>{ctaLabel}</Button>
      </Link>
    </EmptyState>
  );
}
