"use client";

import { Switch } from "@fortknox/ui/components/switch";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { Link } from "@tanstack/react-router";
import { ExternalLink } from "lucide-react";
import { useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import {
  SettingsRow,
  SettingsRowEnd,
} from "@/components/settings/SettingsRows";
import { useSettings } from "@/components/settings/useSettings";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useCanWrite } from "@/lib/hooks/use-can-write";
import { useAppRouter as useRouter } from "@/lib/navigation/app-router";
import { cn } from "@/lib/utils";

/**
 * Company-level toggle for Kundorder (sales orders). Persists
 * company_settings.sales_orders_enabled through the standard settings PUT:
 * the flag gates UI visibility only (the nav row), never correctness. Orders
 * created via API/MCP work regardless, and the /sales-orders pages stay
 * reachable by URL, so turning this off never hides existing orders.
 */
export function SalesOrdersToggle() {
  const t = useTranslations("sales_orders");
  const errorLocale = useLocale() as ErrorLocale;
  const { settings, updateSettings } = useSettings();
  const { canWrite } = useCanWrite();
  const { toast } = useToast();
  const router = useRouter();
  const [isSaving, setIsSaving] = useState(false);

  const enabled = settings?.sales_orders_enabled ?? false;

  async function handleChange(next: boolean) {
    setIsSaving(true);
    try {
      const res = await apiFetch("/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sales_orders_enabled: next }),
      });
      const json = await res.json().catch(() => null);
      if (!res.ok) {
        toast({
          title: t("settings_save_failed_title"),
          description: getErrorMessage(json, { locale: errorLocale }),
          variant: "destructive",
        });
        return;
      }
      updateSettings({ sales_orders_enabled: next });
      // The nav row is gated by the server-rendered dashboard layout, so the
      // SWR patch alone leaves the Kundorder row hidden until a reload.
      router.refresh();
    } catch (err) {
      // A rejected fetch (offline, DNS failure, aborted request) never reaches
      // the !res.ok arm above, and the switch is controlled by the settings
      // context, so it simply stays where it was: without this toast the click
      // looks like a dead control rather than a save that did not happen.
      toast({
        title: t("settings_save_failed_title"),
        description: getErrorMessage(err, { locale: errorLocale }),
        variant: "destructive",
      });
    } finally {
      setIsSaving(false);
    }
  }

  const locked = isSaving || !canWrite;

  return (
    <SettingsRow label={t("settings_heading")} help={t("settings_toggle_help")}>
      <Switch
        id="sales-orders-enabled"
        checked={enabled}
        onCheckedChange={(next) => void handleChange(next)}
        disabled={locked}
      />
      <label
        htmlFor="sales-orders-enabled"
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
            to={"/sales-orders" as string}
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
