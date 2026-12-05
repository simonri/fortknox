"use client";

import { Button } from "@fortknox/ui/components/button";
import { useToast } from "@fortknox/ui/hooks/use-toast";
import { ChevronRight } from "lucide-react";
import { useState } from "react";
import { useLocale, useTranslations } from "use-intl";
import { PLAN_PRICES } from "@/components/settings/billing-plans";
import {
  type ErrorLocale,
  getErrorMessage as getUserErrorMessage,
} from "@/lib/errors/get-error-message";
import { apiFetch } from "@/lib/extensions/api-fetch";
import type { BillingPlan } from "@/lib/stripe/client";
import { cn, formatCurrency } from "@/lib/utils";

/**
 * The billing call to action. Paying companies get the Stripe Customer
 * Portal (manage/cancel) as a quiet row action; everyone else gets the
 * Checkout button for the plan chosen in the offer rows above it. Both POST
 * to a route that returns a hosted Stripe URL we redirect to.
 *
 * `firstChargeDeferred`: the checkout route will defer the first charge to
 * the trial's end (see billing/checkout), so the CTA can truthfully say
 * "0 kr idag" instead of quoting a price.
 */
export function BillingActions({
  isPaying,
  configured,
  plan = "yearly",
  firstChargeDeferred = false,
  className,
}: {
  isPaying: boolean;
  configured: boolean;
  plan?: BillingPlan;
  firstChargeDeferred?: boolean;
  /** Width for the checkout button (e.g. full width inside a plan card). */
  className?: string;
}) {
  const t = useTranslations("settings_billing");
  const errorLocale = useLocale() as ErrorLocale;
  const { toast } = useToast();
  const [loading, setLoading] = useState(false);

  // Accounted's endpoints are its /api paths; apiFetch takes them without /api.
  async function go(endpoint: string, payload?: Record<string, unknown>) {
    setLoading(true);
    try {
      const res = await apiFetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload ?? {}),
      });
      const data = (await res.json().catch(() => ({}))) as {
        url?: string;
        error?: string | { message?: string };
      };
      if (!res.ok || !data.url)
        throw new Error(
          getUserErrorMessage(data, {
            locale: errorLocale,
            fallback: t("checkout_failed"),
          }),
        );
      window.location.href = data.url;
    } catch (e) {
      toast({
        title: t("checkout_failed"),
        description: e instanceof Error ? getUserErrorMessage(e) : undefined,
        variant: "destructive",
      });
      setLoading(false);
    }
  }

  if (isPaying) {
    return (
      <Button
        variant="outline"
        onClick={() => go("/billing/portal")}
        disabled={loading}
      >
        {t("manage_cta")}
      </Button>
    );
  }

  if (!configured) {
    return (
      <Button size="lg" disabled className={cn("w-full sm:w-auto", className)}>
        {t("cta_coming_soon")}
      </Button>
    );
  }

  const label = loading
    ? t("cta_opening")
    : firstChargeDeferred
      ? t("cta_start_deferred")
      : t("cta_start_now", {
          price: formatCurrency(PLAN_PRICES[plan].exVat),
          period: t(`period_${plan}`),
        });

  return (
    <Button
      size="lg"
      onClick={() => go("/billing/checkout", { plan })}
      disabled={loading}
      className={cn("w-full sm:w-auto", className)}
    >
      {label}
      {!loading && <ChevronRight className="h-4 w-4" />}
    </Button>
  );
}
