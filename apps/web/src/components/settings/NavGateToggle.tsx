"use client";

import { Switch } from "@fortknox/ui/components/switch";
import { Link } from "@tanstack/react-router";
import { ExternalLink } from "lucide-react";
import { useState } from "react";
import { useTranslations } from "use-intl";
import {
  SettingsRow,
  SettingsRowEnd,
} from "@/components/settings/SettingsRows";
import { useSaveSettings } from "@/components/settings/use-save-settings";
import { useSettings } from "@/components/settings/useSettings";
import { useCanWrite } from "@/lib/hooks/use-can-write";
import { cn } from "@/lib/utils";

interface NavGateToggleProps {
  /** The company_settings flag the switch writes. */
  setting: "mileage_enabled" | "sales_orders_enabled";
  /** Message namespace with settings_heading, settings_toggle_help, settings_toggle_label, settings_open_page, settings_save_failed_title. */
  namespace: "mileage" | "sales_orders";
  /** The page the feature lives on, linked while it is on. */
  href: string;
}

/**
 * A company-level switch that shows or hides a feature's nav row (Körjournal,
 * Kundorder). The flag gates visibility only, never correctness: records
 * created through the API or MCP work regardless and the pages stay
 * reachable by URL, so turning it off never hides existing data.
 *
 * Port of Accounted's src/components/settings/NavGateToggle.tsx (tenancy.web.08's row), ported early by
 * tenancy.delta.04 as the successor of MileageToggle and SalesOrdersToggle, which the pin deleted. Lucide's
 * ExternalLink for ArrowTopRightOnSquareIcon (kit gap).
 */
export function NavGateToggle({
  setting,
  namespace,
  href,
}: NavGateToggleProps) {
  const t = useTranslations(namespace);
  const { settings, updateSettings } = useSettings();
  const { canWrite } = useCanWrite();
  const saveSettings = useSaveSettings();
  const [isSaving, setIsSaving] = useState(false);

  const enabled = settings?.[setting] ?? false;
  const inputId = `${setting.replace(/_/g, "-")}`;

  async function handleChange(next: boolean) {
    setIsSaving(true);
    const saved = await saveSettings(
      { [setting]: next },
      { failedTitle: t("settings_save_failed_title"), refreshNav: true },
    );
    if (saved) updateSettings({ [setting]: next });
    setIsSaving(false);
  }

  const locked = isSaving || !canWrite;

  return (
    <SettingsRow label={t("settings_heading")} help={t("settings_toggle_help")}>
      <Switch
        id={inputId}
        checked={enabled}
        onCheckedChange={(next) => void handleChange(next)}
        disabled={locked}
      />
      <label
        htmlFor={inputId}
        className={cn(
          "text-sm",
          locked ? "text-muted-foreground" : "cursor-pointer",
        )}
      >
        {t("settings_toggle_label")}
      </label>
      {enabled && (
        <SettingsRowEnd>
          <Link
            to={href as string}
            className="inline-flex items-center gap-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
          >
            <ExternalLink className="h-3.5 w-3.5" />
            {t("settings_open_page")}
          </Link>
        </SettingsRowEnd>
      )}
    </SettingsRow>
  );
}
