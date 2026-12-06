"use client";

import { SettingsRail } from "./SettingsRail";
import { SettingsProvider } from "./useSettings";

/**
 * The settings page layout. Since the V7 shell (2026-11-14) the settings
 * sections are the Inställningar area's sidebar (DashboardNav draws
 * SettingsRail there, search included), so the page is the section's content
 * alone, stretched across the panel like every other page. A phone has no
 * sidebar: there the grouped section picker sits on top of the content.
 *
 * Fortknox (tenancy.delta.04): web_shell's DashboardNav does not draw the area
 * sidebar yet, so the desktop rail stays beside the content here until it does
 * (FOLLOWUPS tenancy.delta.04).
 */
export function SettingsShell({ children }: { children: React.ReactNode }) {
  return (
    <SettingsProvider>
      <div className="space-y-6 md:grid md:grid-cols-[232px_minmax(0,1fr)] md:gap-8 md:space-y-0">
        <div className="md:hidden">
          <SettingsRail display="select" />
        </div>
        <aside className="hidden md:sticky md:top-16 md:block md:max-h-[calc(100vh-7rem)] md:self-start md:overflow-y-auto md:pr-4">
          <SettingsRail display="rail" />
        </aside>
        {/* One centred column for every settings page: rows read best at this
            measure, and a table in it gets the room it needs. */}
        <div className="mx-auto w-full min-w-0 max-w-[880px] pb-12">
          {children}
        </div>
      </div>
    </SettingsProvider>
  );
}
