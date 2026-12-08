import { useEffect } from "react";

/**
 * The browser tab names the active company (crm#1279, Accounted's src/app/(dashboard)/layout.tsx generateMetadata):
 * a byrå with several clients open in several windows tells them apart, and a report beside its huvudbok shows whose
 * books both are. Null when the company has no name: the root's title (the app name) stands.
 */
export function dashboardTabTitle(
  settings: Record<string, unknown> | null | undefined,
  appName: string,
): string | null {
  const companyName = companyNameOf(settings);
  return companyName ? `${companyName} · ${appName}` : null;
}

function companyNameOf(
  settings: Record<string, unknown> | null | undefined,
): string {
  const name = settings?.company_name;
  return typeof name === "string" ? name.trim() : "";
}

/**
 * Sets the tab title while the dashboard shell is mounted and puts the previous title (the root route's app name)
 * back when it unmounts or the title goes away. The SPA has no per-request metadata, so the layout's
 * generateMetadata becomes this effect.
 */
export function useDashboardTabTitle(title: string | null): void {
  useEffect(() => {
    if (title === null) return;
    const previous = document.title;
    document.title = title;
    return () => {
      document.title = previous;
    };
  }, [title]);
}
