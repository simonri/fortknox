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
import { cn } from "@/lib/utils";

/**
 * Company-level toggle for the dimensions register (kostnadsställen &
 * projekt). Persists company_settings.dimensions_enabled through the standard
 * settings PUT: the flag gates UI visibility only (nav row + register),
 * never correctness (dimensions plan §2).
 *
 * Toggling ON registers the codes already present on
 * journal_entry_lines.dimensions but missing from the registry as archived
 * placeholder values. The settings save does that itself
 * (lib/dimensions/import-existing.ts) and answers with the count, which the
 * user is told; when it has no count (the registration failed, or dimensions
 * were already on) the toggle runs the scan through
 * POST /api/dimensions/import-existing instead.
 */
export function DimensionsToggle() {
  const t = useTranslations("dimensions");
  const errorLocale = useLocale() as ErrorLocale;
  const { settings, updateSettings } = useSettings();
  const { canWrite } = useCanWrite();
  const { toast } = useToast();
  const [isSaving, setIsSaving] = useState(false);

  const enabled = settings?.dimensions_enabled ?? false;

  async function handleChange(next: boolean) {
    setIsSaving(true);
    try {
      const res = await apiFetch("/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dimensions_enabled: next }),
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
      updateSettings({ dimensions_enabled: next });

      // The save registered the codes already on lines when it turned
      // dimensions on, and says how many.
      const importedBySave: number | null =
        typeof json?.dimension_codes_imported === "number"
          ? json.dimension_codes_imported
          : null;

      if (next && importedBySave !== null) {
        if (importedBySave > 0) {
          toast({
            title: t("settings_imported_toast_title"),
            description: t("settings_imported_toast", {
              count: importedBySave,
            }),
          });
        }
      } else if (next) {
        // Import scan: registry rows for codes already used on lines. Failure
        // is non-fatal: the toggle stays on and the scan can be re-run by
        // toggling again.
        try {
          const importRes = await apiFetch("/dimensions/import-existing", {
            method: "POST",
          });
          const importJson = await importRes.json().catch(() => null);
          if (importRes.ok) {
            const created: number =
              importJson?.created ?? importJson?.data?.created ?? 0;
            if (created > 0) {
              toast({
                title: t("settings_imported_toast_title"),
                description: t("settings_imported_toast", { count: created }),
              });
            }
          } else {
            toast({
              title: t("settings_import_failed_title"),
              description: getErrorMessage(importJson, { locale: errorLocale }),
              variant: "destructive",
            });
          }
        } catch {
          toast({
            title: t("settings_import_failed_title"),
            variant: "destructive",
          });
        }
      }
    } catch (err) {
      // A rejected fetch (offline, DNS failure, aborted request) never reaches
      // the !res.ok arm above, and the switch is controlled by the settings
      // context, so it simply stays where it was: without this toast the click
      // looks like a dead control rather than a save that did not happen.
      // One toast per failed click, never two: TOAST_LIMIT is 1
      // (components/ui/use-toast.tsx) and a second would evict the first.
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
        id="dimensions-enabled"
        checked={enabled}
        onCheckedChange={(next) => void handleChange(next)}
        disabled={locked}
      />
      <label
        htmlFor="dimensions-enabled"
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
            to={"/dimensions" as string}
            className="inline-flex items-center gap-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
          >
            <ExternalLink className="h-3.5 w-3.5" />
            {t("settings_open_register")}
          </Link>
        </SettingsRowEnd>
      )}
    </SettingsRow>
  );
}
