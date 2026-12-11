"use client";

import { Switch } from "@fortknox/ui/components/switch";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { SettingsLoadError } from "@/components/settings/SettingsLoadError";
import {
  SettingsGroup,
  SettingsRow,
  SettingsSectionHeader,
} from "@/components/settings/SettingsRows";
import { useCompany } from "@/contexts/CompanyContext";
import {
  type ErrorLocale,
  getErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import {
  type CompanyDataChoices,
  DATA_CHOICES,
  type DataChoice,
} from "@/lib/legal/data-choices";
import { useAppRouter as useRouter } from "@/lib/navigation/app-router";

export type { CompanyDataChoices, DataChoice };

/**
 * Kopplingar → Datadelning och AI: three company switches, each saved
 * the moment it moves (PATCH /api/settings/data-sharing), each change a dated
 * line in behandlingshistorik. Owners and admins switch; everyone else sees
 * the same states read-only.
 *
 * Fortknox: the page reads the choices through the ["settings", "data-sharing"] query, so router.refresh() also
 * invalidates it (Next re-ran the server page).
 */
export function DataSharingSettingsContent({
  initialChoices,
}: {
  initialChoices: CompanyDataChoices | null;
}) {
  const t = useTranslations("settings_data_sharing");
  const locale = useLocale() as ErrorLocale;
  const router = useRouter();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const { role, company } = useCompany();
  const canSwitch = role === "owner" || role === "admin";
  const [choices, setChoices] = useState<CompanyDataChoices | null>(
    initialChoices,
  );
  const [busy, setBusy] = useState<DataChoice | null>(null);

  const refresh = () => {
    void queryClient.invalidateQueries({
      queryKey: ["settings", "data-sharing"],
    });
    router.refresh();
  };

  if (!choices) return <SettingsLoadError onRetry={refresh} />;

  async function change(choice: DataChoice, enabled: boolean) {
    setBusy(choice);
    try {
      const res = await apiFetch("/settings/data-sharing", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ [choice]: enabled }),
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        toast({
          title: t("save_failed"),
          description: getErrorMessage(body, {
            statusCode: res.status,
            locale,
          }),
          variant: "destructive",
        });
        return;
      }
      setChoices(body.data as CompanyDataChoices);
      toast({
        title: t(enabled ? `${choice}_on_toast` : `${choice}_off_toast`),
      });
      // The menu and the assistant's entry points read the AI switch.
      if (choice === "ai") refresh();
    } catch (error) {
      toast({
        title: t("save_failed"),
        description: getErrorMessage(error, { locale }),
        variant: "destructive",
      });
    } finally {
      setBusy(null);
    }
  }

  const companyName = company?.name ?? "";

  return (
    <div>
      <SettingsSectionHeader title={t("title")} intro={t("intro")} />
      <SettingsGroup
        label={t("group_label")}
        help={canSwitch ? undefined : t("read_only_help")}
      >
        {DATA_CHOICES.map((choice) => (
          <SettingsRow
            key={choice}
            label={
              <span className="flex flex-col gap-1">
                <span>{t(`${choice}_label`)}</span>
                <span className="text-xs text-muted-foreground">
                  {t(`${choice}_help`, { company: companyName })}
                </span>
              </span>
            }
          >
            <Switch
              checked={choices[choice]}
              disabled={!canSwitch || busy !== null}
              aria-label={t(`${choice}_label`)}
              onCheckedChange={(next) => void change(choice, next)}
            />
          </SettingsRow>
        ))}
      </SettingsGroup>
    </div>
  );
}
