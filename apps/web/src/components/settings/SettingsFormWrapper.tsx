"use client";

import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { Check, Lock } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "use-intl";
import { getErrorMessage as getUserErrorMessage } from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import { useCanWrite } from "@/lib/hooks/use-can-write";
import { cn } from "@/lib/utils";

type SaveResult =
  | Record<string, unknown>
  | {
      updates: Record<string, unknown>;
      onSuccess?: (data: Record<string, unknown>) => void;
    };

interface SettingsFormWrapperProps {
  children: React.ReactNode;
  onSave?: (formData: FormData) => SaveResult;
  className?: string;
}

/**
 * Form shell for settings sections saving to PUT /api/settings. The save
 * affordance is a sticky bar that fades in only when the form is dirty
 * (Fönster concept): a quiet page until you actually change something.
 */
export function SettingsFormWrapper({
  children,
  onSave,
  className,
}: SettingsFormWrapperProps) {
  const t = useTranslations("settings_company");
  const { toast } = useToast();
  const { canWrite } = useCanWrite();
  const [isSaving, setIsSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [dirty, setDirty] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout>>(undefined);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  const handleSubmit = useCallback(
    async (e: React.FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      if (!onSave) return;

      const formData = new FormData(e.currentTarget);
      const saveResult = onSave(formData);

      // Support both plain object and { updates, onSuccess } return types
      const isStructured =
        saveResult &&
        "updates" in saveResult &&
        typeof saveResult.updates === "object";
      const updates = isStructured ? saveResult.updates : saveResult;
      const onSuccess = isStructured
        ? (
            saveResult as {
              onSuccess?: (data: Record<string, unknown>) => void;
            }
          ).onSuccess
        : undefined;

      if (!updates || Object.keys(updates).length === 0) return;

      setIsSaving(true);
      setSaved(false);

      try {
        const response = await apiFetch("/settings", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(updates),
        });

        const result = await response.json();

        if (!response.ok) {
          // Surface the specific Zod field message when the API sent a
          // validation_error envelope: generic "Validation failed" is useless
          // to the user.
          if (
            result?.type === "validation_error" &&
            Array.isArray(result.errors) &&
            result.errors.length > 0
          ) {
            const messages = result.errors
              .map((e: { message?: string }) => e.message)
              .filter(
                (m: unknown): m is string =>
                  typeof m === "string" && m.length > 0,
              );
            if (messages.length > 0) {
              throw new Error(messages.join(" • "));
            }
          }
          throw new Error(result.error || t("wrapper_save_failed_default"));
        }

        onSuccess?.(result.data ?? updates);
        setDirty(false);
        setSaved(true);
        timerRef.current = setTimeout(() => setSaved(false), 2000);
      } catch (error) {
        toast({
          title: t("wrapper_save_failed_title"),
          description:
            error instanceof Error
              ? getUserErrorMessage(error)
              : t("wrapper_try_again"),
          variant: "destructive",
        });
      }

      setIsSaving(false);
    },
    [onSave, toast, t],
  );

  const barVisible = dirty || isSaving || saved;

  return (
    <form
      onSubmit={handleSubmit}
      onInput={() => setDirty(true)}
      // Radix Switch renders a button, so toggling it fires no form input
      // event; catch those clicks too or switch-only changes never reveal
      // the save bar.
      onClickCapture={(e) => {
        const el = e.target as HTMLElement;
        if (el.closest('[role="switch"]:not([disabled])')) setDirty(true);
      }}
      className={className}
    >
      {children}

      {/* Sticky save bar: invisible until the form is dirty. The gradient
          lets rows scroll away underneath without a hard edge. */}
      <div
        className={cn(
          "sticky bottom-0 flex items-center gap-4 bg-gradient-to-t from-background via-background/95 to-transparent px-1 transition-opacity duration-150",
          barVisible
            ? "mt-2 pb-3 pt-6 opacity-100"
            : "pointer-events-none h-0 overflow-hidden py-0 opacity-0",
        )}
        aria-hidden={!barVisible}
      >
        <Button
          type="submit"
          disabled={!canWrite}
          loading={isSaving}
          size="sm"
          tabIndex={barVisible ? 0 : -1}
          title={!canWrite ? t("wrapper_readonly_tooltip") : undefined}
        >
          {isSaving ? (
            t("wrapper_saving")
          ) : !canWrite ? (
            <>
              <Lock className="mr-2 h-3.5 w-3.5" />
              {t("wrapper_save_changes")}
            </>
          ) : (
            t("wrapper_save_changes")
          )}
        </Button>
        {saved ? (
          <span className="flex items-center gap-2 text-sm text-muted-foreground animate-in fade-in duration-150">
            <Check className="h-3.5 w-3.5" />
            {t("wrapper_saved")}
          </span>
        ) : (
          <span className="text-xs text-muted-foreground">
            {t("wrapper_unsaved")}
          </span>
        )}
      </div>
    </form>
  );
}

interface SettingsSaveBarProps {
  visible: boolean;
  saving: boolean;
  saved: boolean;
  /** False for a read-only member: the button locks with a tooltip. */
  canWrite?: boolean;
  /** Extra reasons the save cannot run yet (an invalid field). */
  disabled?: boolean;
  /**
   * Outside a <form>: what the button runs. Without it the button submits
   * the form it sits in (SettingsFormWrapper).
   */
  onSave?: () => void;
  /** A quiet secondary action beside the save button (e.g. "Återställ"). */
  secondary?: React.ReactNode;
}

/**
 * The Fönster save bar: sticky at the bottom of its container and invisible
 * until something changed. SettingsFormWrapper renders it for the forms
 * that save to /api/settings; a section that saves elsewhere (the first
 * fiscal year) renders it directly with `onSave`.
 *
 * Ported ahead by tenancy.delta.03 for FiscalPeriodEditor; SettingsFormWrapper itself renders it once
 * tenancy.delta.04 brings this file to the pin (its own bar above is the old copy of the same markup).
 */
export function SettingsSaveBar({
  visible,
  saving,
  saved,
  canWrite = true,
  disabled = false,
  onSave,
  secondary,
}: SettingsSaveBarProps) {
  const t = useTranslations("settings_company");
  return (
    // The gradient lets rows scroll away underneath without a hard edge.
    <div
      className={cn(
        "sticky bottom-[var(--bottom-nav-h)] flex items-center gap-4 bg-gradient-to-t from-background via-background/95 to-transparent px-1 transition-opacity duration-150",
        visible
          ? "mt-2 pb-3 pt-6 opacity-100"
          : "pointer-events-none h-0 overflow-hidden py-0 opacity-0",
      )}
      aria-hidden={!visible}
    >
      <Button
        type={onSave ? "button" : "submit"}
        onClick={onSave}
        disabled={!canWrite || disabled}
        loading={saving}
        tabIndex={visible ? 0 : -1}
        title={!canWrite ? t("wrapper_readonly_tooltip") : undefined}
      >
        {saving ? (
          t("wrapper_saving")
        ) : !canWrite ? (
          <>
            <Lock className="h-3.5 w-3.5" />
            {t("wrapper_save_changes")}
          </>
        ) : (
          t("wrapper_save_changes")
        )}
      </Button>
      {secondary}
      {saved ? (
        <span className="flex items-center gap-2 text-sm text-muted-foreground animate-in fade-in duration-150">
          <Check className="h-3.5 w-3.5" />
          {t("wrapper_saved")}
        </span>
      ) : (
        <span className="text-xs text-muted-foreground">
          {t("wrapper_unsaved")}
        </span>
      )}
    </div>
  );
}
