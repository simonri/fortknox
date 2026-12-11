"use client";

/**
 * Dashboard sidebar brand mark: the top-left home link (WL-12 slice A3).
 *
 * On a branded host with an uploaded logo it renders that logo; on every
 * other host it renders exactly the legacy `getBranding().logoPath` image
 * with the same dimensions, classes and aria-label as before, keeping
 * default hosts byte-identical.
 *
 * With `showLabel` (expanded sidebar) a branded host without an uploaded
 * logo renders the brand's app name beside the mark (byra-editable in the
 * Varumärke settings). With an uploaded logo the logo carries the brand
 * alone (same product call as BrandWordmark, 2026-08-05: byrå logos usually
 * carry their own name, so logo + text read as a duplicate). Unbranded
 * hosts never show a label.
 *
 * Fortknox: next/image becomes a plain <img> with the same box. The tenant logo was `unoptimized` already (the
 * browser fetches the public object directly); the default mark is a static asset.
 */

import { Link } from "@tanstack/react-router";
import { useCompanyOptional } from "@/contexts/CompanyContext";
import { useBranding } from "@/lib/branding/brand-context";
import { DEFAULT_LOGO_PATH } from "@/lib/branding/service";
import { cn } from "@/lib/utils";

export function BrandHomeLink({ showLabel = false }: { showLabel?: boolean }) {
  const { appName, logoUrl, logoPath, brand } = useBranding();
  const label = brand && !logoUrl ? brand.appName : null;
  // Byrå team members (any role) home to the cockpit, never to "/" (which
  // would open whatever client company happens to be active). Everyone
  // outside a byrå keeps the legacy home link.
  const byraTeam = useCompanyOptional()?.byraTeam;
  const homeHref = byraTeam ? "/byra" : "/";
  return (
    <Link
      to={homeHref}
      aria-label={appName}
      className="flex min-w-0 items-center gap-2 rounded-md"
    >
      {logoUrl ? (
        <img
          src={logoUrl}
          alt=""
          width={26}
          height={26}
          // Byrå logos are mostly wide wordmarks (up to 8:1), not square
          // marks: a fixed 26px square shrank them to a few pixels tall. Keep
          // the row height, let the width follow the logo up to the sidebar.
          className="h-[26px] w-auto max-w-full rounded-lg object-contain object-left"
          decoding="async"
        />
      ) : (
        <img
          src={logoPath}
          alt=""
          width={20}
          height={20}
          // Stil v3 sidebar: a 20px mark with the 6px radius of the controls.
          // The built-in mark is a dark tile: it inverts on the dark frame, as
          // the dark boards draw it (a deployment's own logo is left as it is).
          className={cn(
            "h-5 w-5 rounded-md",
            logoPath === DEFAULT_LOGO_PATH && "dark:invert",
          )}
          decoding="async"
        />
      )}
      {showLabel && label && (
        <span
          className="truncate font-display text-base tracking-tight text-foreground"
          style={{ fontWeight: 700 }}
        >
          {label}
        </span>
      )}
    </Link>
  );
}
